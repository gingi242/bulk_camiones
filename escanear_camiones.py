"""Captura en paralelo los perfiles 2D de dos SICK LMS511 instalados en un pórtico."""

import argparse
import asyncio
from collections.abc import AsyncGenerator, Callable
from contextlib import aclosing, suppress
import csv
from dataclasses import dataclass, field
from hashlib import sha256
from ipaddress import IPv4Address
import json
import math
import os
from pathlib import Path
from shutil import which
import struct
import subprocess
import sys
import tempfile
from threading import Event
import time
from typing import TextIO

from sensores_sick import ColaConnection, cola_dialects, discover_sensors, split_telegram

DEFAULT_IPS = {"vertical": "198.168.1.13", "horizontal": "198.168.1.12"}
DEFAULT_PORT = 2111
DEFAULT_TIMEOUT = 10
DEFAULT_OUTPUT = Path("capturas")

Scan = tuple[int, int, dict]
ScanSource = Callable[[str, str], AsyncGenerator[Scan, None]]

# Cabecera del LMS5xx sin los nombres ASCII del comando y la variable.
BINARY_SCAN_HEADER = struct.Struct(">4xIBBHHII14xH")
BINARY_CHANNEL_HEADER = struct.Struct(">5sffiHH")

POSTGRES_IMPORT_SQL = r"""
\encoding UTF8
BEGIN;
CREATE TEMP TABLE lineas_captura (
    linea bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    registro jsonb NOT NULL
) ON COMMIT DROP;
\copy pg_temp.lineas_captura (registro) FROM PSTDIN WITH (FORMAT csv, ENCODING 'UTF8')
SELECT id_sesion
FROM esc_camiones.importar_sesion(:'codigo', :'archivo', :'sha256', :'demo'::boolean);
COMMIT;
"""


class CaptureError(Exception):
    """La captura no puede continuar con ambos sensores."""

    def __init__(self, message: str, sensor: str | None = None) -> None:
        super().__init__(message)
        self.sensor = sensor


class PostgresImportError(Exception):
    """No se pudo confirmar la importación de la captura."""


@dataclass
class CaptureControls:
    paused: Event = field(default_factory=Event)
    stop_requested: Event = field(default_factory=Event)


@dataclass(frozen=True)
class CaptureResult:
    path: Path | None
    counts: dict[str, int]
    error: str | None = None
    failed_sensor: str | None = None
    interrupted: bool = False
    postgres_session_id: int | None = None
    postgres_error: str | None = None


def add_distance_channel(
    channels: dict, raw_name: bytes, scale: float, offset: float, start_angle: int,
    angle_step: int, samples: list[int] | tuple[int, ...],
) -> None:
    name = raw_name.decode("ascii")
    if name not in ("DIST1", "DIST2", "DIST3", "DIST4", "DIST5") or name in channels:
        raise ValueError(f"canal de distancia inesperado ({name})")
    if not math.isfinite(scale) or scale <= 0 or not math.isfinite(offset):
        raise ValueError(f"escala inválida en {name}")
    if not 0 < angle_step <= 0xFFFF or not 0 < len(samples) <= 0xFFFF:
        raise ValueError(f"paso angular o cantidad de muestras inválidos en {name}")
    if min(samples) < 0 or max(samples) > 0xFFFF:
        raise ValueError(f"muestra de distancia fuera de rango en {name}")
    channels[name] = {
        "start_angle_deg": start_angle / 10_000,
        "angle_step_deg": angle_step / 10_000,
        "distances_mm": [value * scale + offset if value >= 16 else None for value in samples],
    }


def parse_lmdscandata(fields: list[bytes]) -> dict:
    """Decodifica la cabecera y los canales de distancia CoLa A del LMS511."""
    # Cada encoder habilitado agrega dos campos antes del número de canales DIST.
    encoder_count = int(fields[18], 16)
    if not 0 <= encoder_count <= 3:
        raise ValueError("cantidad de encoders fuera de rango")

    channel_count_index = 19 + 2 * encoder_count
    channel_count = int(fields[channel_count_index], 16)
    if not 1 <= channel_count <= 5:
        raise ValueError("se esperaban entre uno y cinco canales de distancia")

    channels = {}
    cursor = channel_count_index + 1
    for _ in range(channel_count):
        raw_name, raw_scale, raw_offset, raw_start, raw_step, raw_count = fields[cursor:cursor + 6]
        # Los dos primeros campos son IEEE 754 y el ángulo inicial es un entero con signo.
        scale, offset, start_angle = struct.unpack(
            ">ffi", struct.pack(">III", int(raw_scale, 16), int(raw_offset, 16), int(raw_start, 16))
        )
        angle_step = int(raw_step, 16)
        sample_count = int(raw_count, 16)
        first_sample = cursor + 6
        cursor = first_sample + sample_count
        if not 0 < sample_count <= 0xFFFF:
            raise ValueError("cantidad de muestras fuera de rango")
        if cursor >= len(fields):  # Tras las distancias debe aparecer el contador de canales RSSI.
            raise ValueError(f"faltan campos al final de {raw_name!r}")
        samples = [int(value, 16) for value in fields[first_sample:cursor]]
        add_distance_channel(channels, raw_name, scale, offset, start_angle, angle_step, samples)

    return {
        "serial_number": int(fields[4], 16),
        "device_status": [int(fields[5], 16), int(fields[6], 16)],
        "telegram_counter": int(fields[7], 16),
        "scan_counter": int(fields[8], 16),
        "sensor_scan_start_us": int(fields[9], 16),
        "sensor_transmission_us": int(fields[10], 16),
        "distance_channels": channels,
    }


def parse_binary_lmdscandata(data: bytes) -> dict:
    serial, status, reserved, telegram_count, scan_count, scan_start, transmission, encoder_count = (
        BINARY_SCAN_HEADER.unpack_from(data)
    )
    if encoder_count > 3:
        raise ValueError("cantidad de encoders fuera de rango")
    cursor = BINARY_SCAN_HEADER.size + encoder_count * 6
    (channel_count,) = struct.unpack_from(">H", data, cursor)
    if not 1 <= channel_count <= 5:
        raise ValueError("se esperaban entre uno y cinco canales de distancia")
    channels = {}
    cursor += 2
    for _ in range(channel_count):
        name, scale, offset, start_angle, angle_step, count = BINARY_CHANNEL_HEADER.unpack_from(data, cursor)
        cursor += BINARY_CHANNEL_HEADER.size
        samples = struct.unpack_from(f">{count}H", data, cursor)
        cursor += 2 * count
        add_distance_channel(channels, name, scale, offset, start_angle, angle_step, samples)
    if len(data) < cursor + 2:
        raise ValueError("falta el contador de canales RSSI")
    return {
        "serial_number": serial,
        "device_status": [status, reserved],
        "telegram_counter": telegram_count,
        "scan_counter": scan_count,
        "sensor_scan_start_us": scan_start,
        "sensor_transmission_us": transmission,
        "distance_channels": channels,
    }


async def read_scan(connection: ColaConnection, on_subscribed: Callable[[], None] | None = None) -> Scan:
    while True:
        payload = await connection.receive()
        received_monotonic_ns = time.monotonic_ns()
        received_unix_ns = time.time_ns()
        kind, command, data = split_telegram(payload)
        if kind == b"sFA":
            error = payload.hex(" ") if connection.binary else payload.decode("ascii", errors="replace")
            raise CaptureError(f"SOPAS devolvió {error}.")
        if command != b"LMDscandata":
            continue
        if kind == b"sEA":
            status = data if connection.binary else data.strip()
            if status != connection.flag(True):
                raise CaptureError("El sensor rechazó la suscripción a LMDscandata.")
            if on_subscribed is not None:
                on_subscribed()
        if kind in (b"sSN", b"sRA"):
            scan = parse_binary_lmdscandata(data) if connection.binary else parse_lmdscandata(payload.split())
            return received_monotonic_ns, received_unix_ns, scan


async def stop_stream(connection: ColaConnection) -> None:
    try:
        async with asyncio.timeout(1):
            stop = connection.flag(False)
            await connection.send(b"sEN LMDscandata " + stop)
            # Consume los escaneos en tránsito antes de que el sensor confirme el cierre.
            while await connection.receive() != b"sEA LMDscandata " + stop:
                pass
    except (OSError, TimeoutError, asyncio.IncompleteReadError, asyncio.LimitOverrunError, ValueError):
        pass
    finally:
        await connection.close()


async def sensor_scans(
    orientation: str,
    ip: str,
    port: int,
    timeout: float,
    on_state: Callable[[int], None] | None = None,
) -> AsyncGenerator[Scan, None]:
    endpoint = f"{orientation.capitalize()} ({ip}:{port})"
    connection = None
    subscribed = False
    waiting_for = "la conexión TCP"
    try:
        for attempt, binary in enumerate(cola_dialects(port)):
            waiting_for = "la conexión TCP"
            async with asyncio.timeout(timeout):
                reader, writer = await asyncio.open_connection(ip, port)
            connection = ColaConnection(reader, writer, binary)
            confirmed = False
            waiting_for = "una respuesta CoLa"
            try:
                if on_state is not None:
                    with suppress(TimeoutError):
                        async with asyncio.timeout(min(timeout, 0.8)):
                            state = await connection.read_variable(b"SCdevicestate")
                        confirmed = True
                        if state:
                            with suppress(ValueError):
                                on_state(state[0] if binary else int(state, 16))
                async with asyncio.timeout(timeout):
                    await connection.send(b"sEN LMDscandata " + connection.flag(True))
                loop = asyncio.get_running_loop()
                async with asyncio.timeout(timeout if confirmed else min(timeout, 1.5)) as first_read:
                    def confirm_subscription() -> None:
                        nonlocal subscribed, waiting_for
                        if not subscribed:
                            subscribed = True
                            waiting_for = "un escaneo"
                            first_read.reschedule(loop.time() + timeout)

                    first = await read_scan(connection, confirm_subscription)
                subscribed = True
                break
            except (TimeoutError, asyncio.IncompleteReadError, asyncio.LimitOverrunError, OSError, ValueError):
                if attempt or confirmed or subscribed:
                    raise
                await connection.close()
                connection = None

        yield first
        waiting_for = "un escaneo"
        while True:
            async with asyncio.timeout(timeout):
                scan = await read_scan(connection)
            yield scan
    except TimeoutError as exc:
        if waiting_for == "una respuesta CoLa":
            raise CaptureError(f"{endpoint} no confirmó la suscripción CoLa a LMDscandata.", orientation) from exc
        raise CaptureError(f"{endpoint} agotó la espera de {timeout:g} s por {waiting_for}.", orientation) from exc
    except asyncio.IncompleteReadError as exc:
        raise CaptureError(f"{endpoint} cerró la conexión durante la captura.", orientation) from exc
    except (IndexError, ValueError, struct.error, asyncio.LimitOverrunError) as exc:
        raise CaptureError(f"{endpoint} envió un telegrama inválido. {exc}", orientation) from exc
    except (CaptureError, OSError) as exc:
        raise CaptureError(f"{endpoint}. {exc}", orientation) from exc
    finally:
        if connection is not None:
            if subscribed:
                await stop_stream(connection)
            else:
                await connection.close()


async def simulate_scans(orientation: str) -> AsyncGenerator[Scan, None]:
    """Genera perfiles 2D para probar el panel y el guardado sin hardware."""
    start_angle, step, sample_count = -5.0, 0.5, 381
    angles = [math.radians(start_angle + index * step) for index in range(sample_count)]
    rays = [(math.cos(angle), math.sin(angle)) for angle in angles]
    vertical = orientation == "vertical"
    backdrop = 5.6 if vertical else 10.2
    start_ns = time.monotonic_ns()
    counter = 0
    while True:
        received_ns = time.monotonic_ns()
        simulated_us = (received_ns - start_ns) // 1_000
        phase = simulated_us / 1_000_000 % 16
        truck_depth = (1.8 if phase < 5 else 2.2) if vertical else 8.8 - 0.64 * phase
        truck_center = 0.30 * math.sin(phase / 3)
        distances = []
        for dx, dy in rays:
            if dy <= 0.03:
                distances.append(None)
                continue
            wall = 4.5 / abs(dx) if abs(dx) > 0.001 else math.inf
            distance = min(wall, backdrop / dy)
            truck = truck_depth / dy
            if 2.5 < phase < 10.5 and abs(truck * dx - truck_center) < 1.2:
                distance = min(distance, truck)
            distances.append(round(distance * 1_000))

        scan = {
            "simulated": True,
            "serial_number": None,
            "telegram_counter": counter,
            "scan_counter": counter,
            "sensor_scan_start_us": simulated_us % (1 << 32),
            "sensor_transmission_us": simulated_us % (1 << 32),
            "distance_channels": {
                "DIST1": {"start_angle_deg": start_angle, "angle_step_deg": step, "distances_mm": distances},
            },
        }
        yield received_ns, time.time_ns(), scan
        counter = (counter + 1) % (1 << 16)
        await asyncio.sleep(0.04)


async def capture(
    sensors: dict[str, str],
    output: TextIO,
    counts: dict[str, int],
    *,
    port: int,
    timeout: float,
    duration: float | None,
    controls: CaptureControls | None = None,
    on_scan: Callable[[dict, bool], None] | None = None,
    demo: bool = False,
    scan_source: ScanSource | None = None,
) -> None:
    if controls is not None and controls.stop_requested.is_set():
        return
    start_ns = time.monotonic_ns()
    both_ready = asyncio.Event()
    receiving = set()

    async def record_sensor(orientation: str, ip: str) -> None:
        if scan_source is not None:
            source = scan_source(orientation, ip)
        else:
            source = simulate_scans(orientation) if demo else sensor_scans(orientation, ip, port, timeout)
        async with aclosing(source):
            async for received_ns, unix_ns, scan in source:
                if controls is not None and controls.stop_requested.is_set():
                    return
                if received_ns < start_ns:
                    continue
                record = {
                    "sensor": orientation,
                    "ip": None if demo else ip,
                    "received_unix_ns": unix_ns,
                    "elapsed_ns": received_ns - start_ns,
                    **scan,
                }
                saved = controls is None or not controls.paused.is_set()
                if saved:
                    output.write(json.dumps(record, separators=(",", ":"), allow_nan=False) + "\n")
                    counts[orientation] += 1
                if on_scan is not None:
                    on_scan(record, saved)
                receiving.add(orientation)
                if len(receiving) == len(sensors):
                    both_ready.set()

    async def stop_after(seconds: float) -> None:
        await both_ready.wait()
        await asyncio.sleep(seconds)

    async def wait_for_stop(stop_requested: Event) -> None:
        while not stop_requested.is_set():
            await asyncio.sleep(0.05)

    tasks = [asyncio.create_task(record_sensor(orientation, ip)) for orientation, ip in sensors.items()]
    if duration is not None:
        tasks.append(asyncio.create_task(stop_after(duration)))
    if controls is not None:
        tasks.append(asyncio.create_task(wait_for_stop(controls.stop_requested)))

    try:
        completed, _ = await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
        for task in completed:
            task.result()
    finally:
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)


def import_capture(path: Path) -> int:
    """Importa una captura cerrada y devuelve su identificador en PostgreSQL."""
    psql = which("psql")
    if psql is None:
        raise PostgresImportError("No se encontró psql en el PATH.")

    env = os.environ.copy()
    env.setdefault("PGHOST", "127.0.0.1")
    env.setdefault("PGDATABASE", "bulk_camiones")
    env.setdefault("PGCONNECT_TIMEOUT", "5")
    digest = sha256()
    try:
        path = path.resolve()
        if path.name not in ("escaneos.jsonl", "escaneos.incompletos.jsonl"):
            raise PostgresImportError("Indica un archivo escaneos.jsonl o escaneos.incompletos.jsonl.")

        with tempfile.TemporaryDirectory() as directory:
            script = Path(directory) / "importar.sql"
            script.write_text(POSTGRES_IMPORT_SQL, encoding="utf-8")
            with tempfile.TemporaryFile("w+", encoding="utf-8", newline="") as data:
                writer = csv.writer(data, quoting=csv.QUOTE_ALL, lineterminator="\n")
                with path.open("rb") as source:
                    for line in source:
                        digest.update(line)
                        writer.writerow([line.decode("utf-8").rstrip("\r\n")])
                data.seek(0)

                result = subprocess.run(
                    [psql, "-X", "-w", "-qAt", "-v", "ON_ERROR_STOP=1",
                     "-v", f"codigo={path.parent.name}", "-v", f"archivo={path.name}",
                     "-v", f"sha256={digest.hexdigest()}", "-v", f"demo={path.parent.parent.name == 'demo'}",
                     "-f", str(script)],
                    stdin=data, capture_output=True, encoding="utf-8", errors="replace", env=env,
                    creationflags=subprocess.CREATE_NO_WINDOW if sys.platform == "win32" else 0,
                )
    except (OSError, UnicodeError) as exc:
        raise PostgresImportError(str(exc)) from exc
    except KeyboardInterrupt as exc:
        raise PostgresImportError("Se interrumpió la carga en PostgreSQL.") from exc

    if result.returncode:
        raise PostgresImportError(result.stderr.strip() or f"psql terminó con código {result.returncode}.")
    try:
        return int(result.stdout.strip())
    except ValueError as exc:
        raise PostgresImportError("PostgreSQL no devolvió el identificador de sesión.") from exc


def run_session(
    sensors: dict[str, str],
    directory: Path,
    *,
    port: int = DEFAULT_PORT,
    timeout: float = DEFAULT_TIMEOUT,
    duration: float | None = None,
    controls: CaptureControls | None = None,
    on_open: Callable[[Path], None] | None = None,
    on_scan: Callable[[dict, bool], None] | None = None,
    demo: bool = False,
    postgres: bool = False,
    scan_source: ScanSource | None = None,
) -> CaptureResult:
    counts = dict.fromkeys(sensors, 0)
    saved_path = None
    interrupted = False
    error = failed_sensor = None
    if demo:
        directory = directory / "demo"
    try:
        directory.mkdir(parents=True, exist_ok=True)
        timestamp = time.strftime("%Y%m%dT%H%M%SZ", time.gmtime())
        session = Path(tempfile.mkdtemp(prefix=f"{timestamp}-", dir=directory))
        partial = session / "escaneos.incompletos.jsonl"
        with partial.open("x", encoding="utf-8", newline="\n") as output:
            saved_path = partial
            if on_open is not None:
                on_open(partial)
            try:
                asyncio.run(capture(
                    sensors, output, counts, port=port, timeout=timeout, duration=duration,
                    controls=controls, on_scan=on_scan, demo=demo, scan_source=scan_source,
                ))
            except KeyboardInterrupt:
                interrupted = True
            if not all(counts.values()):
                raise CaptureError("Se detuvo antes de registrar escaneos de ambos sensores.")
        saved_path = partial.rename(session / "escaneos.jsonl")
    except CaptureError as exc:
        error, failed_sensor = str(exc), exc.sensor
    except OSError as exc:
        error = str(exc)

    postgres_session_id = postgres_error = None
    if postgres and saved_path is not None:
        try:
            postgres_session_id = import_capture(saved_path)
        except PostgresImportError as exc:
            postgres_error = str(exc)

    return CaptureResult(
        saved_path, counts, error, failed_sensor, interrupted,
        postgres_session_id=postgres_session_id, postgres_error=postgres_error,
    )


def positive_seconds(value: str) -> float:
    seconds = float(value)
    if not math.isfinite(seconds) or seconds <= 0:
        raise argparse.ArgumentTypeError("indique un número de segundos mayor que cero")
    return seconds


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--ip-vertical", type=IPv4Address, default=DEFAULT_IPS["vertical"], help="IP vertical (%(default)s)")
    parser.add_argument("--ip-horizontal", type=IPv4Address, default=DEFAULT_IPS["horizontal"], help="IP horizontal (%(default)s)")
    parser.add_argument("--puerto", type=int, default=DEFAULT_PORT, help="puerto TCP CoLa (%(default)s)")
    parser.add_argument("--duracion", type=positive_seconds, help="segundos de captura desde que ambos sensores envían")
    parser.add_argument(
        "--espera", type=positive_seconds, default=DEFAULT_TIMEOUT,
        help="espera máxima de conexión o escaneo en segundos (%(default)s)",
    )
    parser.add_argument("--salida", type=Path, default=DEFAULT_OUTPUT, help="directorio de sesiones (%(default)s)")
    storage = parser.add_mutually_exclusive_group()
    storage.add_argument("--postgres", action="store_true", help="carga la captura en PostgreSQL al cerrarla")
    storage.add_argument("--importar-jsonl", type=Path, metavar="ARCHIVO", help="carga una captura JSONL cerrada")
    storage.add_argument("--descubrir", action="store_true", help="busca sensores SICK y verifica sus puertos CoLa")
    args = parser.parse_args()
    if args.importar_jsonl is not None:
        try:
            session_id = import_capture(args.importar_jsonl)
        except PostgresImportError as exc:
            print(f"Error de PostgreSQL. {exc}", file=sys.stderr)
            return 1
        print(f"Sesión {session_id} en PostgreSQL.", flush=True)
        return 0

    if not 1 <= args.puerto <= 65535:
        parser.error("--puerto debe estar entre 1 y 65535")
    if args.descubrir:
        try:
            devices = discover_sensors(args.puerto, (str(args.ip_vertical), str(args.ip_horizontal)), notice=print)
        except OSError as exc:
            print(f"Error de descubrimiento. {exc}", file=sys.stderr)
            return 1
        for device in devices:
            print(device.describe())
        if not devices:
            print("No se encontraron sensores SICK.")
        return 0
    if args.ip_vertical == args.ip_horizontal:
        parser.error("cada sensor requiere una dirección IP distinta")

    sensors = {"vertical": str(args.ip_vertical), "horizontal": str(args.ip_horizontal)}
    seen = set()

    def announce_scan(record: dict, saved: bool) -> None:
        orientation = record["sensor"]
        if orientation not in seen:
            seen.add(orientation)
            print(f"{orientation.capitalize()} ({record['ip']}:{args.puerto}) está enviando escaneos.", flush=True)
            if seen == sensors.keys():
                print("Ambos sensores en captura.", flush=True)

    result = run_session(
        sensors, args.salida, port=args.puerto, timeout=args.espera, duration=args.duracion,
        on_open=lambda _: print(f"Conectando a ambos LMS511 por TCP {args.puerto}.", flush=True),
        on_scan=announce_scan, postgres=args.postgres,
    )
    if result.error:
        print(f"Captura incompleta. {result.error}", file=sys.stderr)
    elif result.interrupted:
        print("\nCaptura detenida por el operador.", flush=True)
    if result.path is not None:
        summary = ", ".join(f"{name} {count}" for name, count in result.counts.items())
        print(f"{result.path} ({summary})", flush=True)
    if result.postgres_session_id is not None:
        print(f"Sesión {result.postgres_session_id} en PostgreSQL.", flush=True)
    if result.postgres_error:
        print(f"Error de PostgreSQL. {result.postgres_error}", file=sys.stderr)
    return int(result.error is not None or result.postgres_error is not None)


if __name__ == "__main__":
    sys.exit(main())
