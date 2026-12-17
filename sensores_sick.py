"""Descubrimiento AutoIP y comunicación CoLa con los sensores SICK."""

import asyncio
from collections.abc import Callable
from contextlib import suppress
from dataclasses import dataclass
from functools import reduce
from ipaddress import IPv4Address, IPv4Interface
import json
from operator import xor
import os
import socket
import subprocess
import sys
import time
from xml.etree import ElementTree


STX = b"\x02"
ETX = b"\x03"
COLA_B_STX = STX * 4
DISCOVERY_PORT = 30718
COLA_PORTS = (2111, 2112)
SICK_MAC_PREFIX = b"\x00\x06\x77"


@dataclass(frozen=True)
class DiscoveredSensor:
    ip: str
    model: str | None
    port: int | None = None
    binary: bool = False
    source: str = "AutoIP"

    def describe(self) -> str:
        model = self.model or "SICK"
        if self.port is None:
            return f"{self.ip} · {model} · Detectado por {self.source}, sin conexión CoLa confirmada"
        dialect = "B" if self.binary else "A"
        return f"{self.ip} · {model} · CoLa {dialect} en TCP {self.port}"


@dataclass(frozen=True)
class AutoIPDevice:
    ip: IPv4Address
    model: str | None = None
    ports: tuple[int, ...] = ()


@dataclass
class ColaConnection:
    reader: asyncio.StreamReader
    writer: asyncio.StreamWriter
    binary: bool

    async def send(self, payload: bytes) -> None:
        if self.binary:
            checksum = reduce(xor, payload, 0)
            frame = COLA_B_STX + len(payload).to_bytes(4, "big") + payload + bytes([checksum])
        else:
            frame = STX + payload + ETX
        self.writer.write(frame)
        await self.writer.drain()

    async def receive(self) -> bytes:
        if self.binary:
            await self.reader.readuntil(COLA_B_STX)
            size = int.from_bytes(await self.reader.readexactly(4), "big")
            if not 1 <= size <= 1024 * 1024:
                raise ValueError("longitud CoLa B fuera de rango")
            frame = await self.reader.readexactly(size + 1)
            if reduce(xor, frame, 0):
                raise ValueError("checksum CoLa B incorrecto")
            return frame[:-1]

        while True:
            frame = await self.reader.readuntil(ETX)
            _, start, payload = frame[:-1].rpartition(STX)
            if start:
                return payload

    async def read_variable(self, name: bytes) -> bytes | None:
        await self.send(b"sRN " + name)
        while True:
            kind, command, value = split_telegram(await self.receive())
            if kind == b"sRA" and command == name:
                return value
            if kind == b"sFA":
                return None

    def flag(self, enabled: bool) -> bytes:
        if self.binary:
            return bytes([int(enabled)])
        return b"1" if enabled else b"0"

    async def close(self) -> None:
        self.writer.close()
        with suppress(OSError, TimeoutError):
            async with asyncio.timeout(1):
                await self.writer.wait_closed()


def split_telegram(payload: bytes) -> tuple[bytes, bytes, bytes]:
    kind, _, rest = payload.partition(b" ")
    command, _, data = rest.partition(b" ")
    return kind, command, data


def cola_dialects(port: int) -> tuple[bool, bool]:
    return (True, False) if port == 2112 else (False, True)


def local_interfaces() -> set[IPv4Interface]:
    if sys.platform == "win32":
        result = subprocess.run(
            ["powershell.exe", "-NoProfile", "-NonInteractive", "-Command",
             "$ErrorActionPreference = 'Stop'; "
             "[Net.NetworkInformation.NetworkInterface]::GetAllNetworkInterfaces() | "
             "Where-Object OperationalStatus -eq Up | "
             "ForEach-Object { $_.GetIPProperties().UnicastAddresses } | "
             "Where-Object { $_.Address.AddressFamily -eq 'InterNetwork' } | "
             "ForEach-Object { [pscustomobject]@{ IP = $_.Address.ToString(); Mask = $_.IPv4Mask.ToString() } } | "
             "ConvertTo-Json -Compress"],
            capture_output=True, text=True, check=True, timeout=6,
            creationflags=subprocess.CREATE_NO_WINDOW,
        )
        rows = json.loads(result.stdout or "[]")
        if isinstance(rows, dict):
            rows = [rows]
        addresses = [IPv4Interface(f"{row['IP']}/{row['Mask']}") for row in rows]
    elif sys.platform.startswith("linux"):
        result = subprocess.run(
            ["ip", "-j", "-4", "address", "show", "up"],
            capture_output=True, text=True, check=True, timeout=3,
        )
        addresses = [
            IPv4Interface(f"{entry['local']}/{entry['prefixlen']}")
            for interface in json.loads(result.stdout) for entry in interface["addr_info"]
        ]
    else:
        return set()
    return {address for address in addresses if not address.ip.is_loopback and address.network.prefixlen < 32}


def autoip_field(data: bytes, tag: bytes, size: int) -> bytes:
    start = data.find(tag)
    return data[start + 6:start + 6 + size] if start >= 0 else b""


def sick_mac(text: str) -> bool:
    mac = text.lower().replace("-", "").replace(":", "")
    if len(mac) != 12:
        return False
    try:
        return bytes.fromhex(mac).startswith(SICK_MAC_PREFIX)
    except ValueError:
        return False


def parse_discovery_reply(data: bytes, request_id: bytes) -> AutoIPDevice | None:
    # AutoIP emplea una cabecera de 16 bytes. Las variantes antiguas responden
    # con NetScanResult en XML y las recientes con campos binarios etiquetados.
    if len(data) < 16:
        return None
    body = data[16:]
    matched = data[10:14] == request_id
    vendor_mac = data[4:10].startswith(SICK_MAC_PREFIX)
    if data[0] == 0x90 and body.removeprefix(b"\xef\xbb\xbf").lstrip().startswith(b"<"):
        if b"<!DOCTYPE" in body or int.from_bytes(data[2:4], "big") != len(body):
            return None
        try:
            xml = ElementTree.fromstring(body.rstrip(b"\x00"))
        except ElementTree.ParseError:
            return None
        result = xml if xml.tag == "NetScanResult" else xml.find(".//NetScanResult")
        if result is None:
            return None
        if not (matched or vendor_mac or sick_mac(result.get("MACAddr", ""))):
            return None
        items = {item.get("key"): item.get("value", "") for item in result.iter("Item")}
        ip = items.get("IPAddress", "").strip()
        model = items.get("DeviceType") or None
        ports = []
        for key in ("HostPortNo", "AuxPortNo"):
            value = items.get(key, "")
            if value.isascii() and value.isdecimal() and len(value) <= 5 and 1 <= int(value) <= 65535:
                ports.append(int(value))
    else:
        address_bytes = autoip_field(body, b"EIPa", 4)
        vendor_mac = vendor_mac or autoip_field(body, b"EMAC", 6).startswith(SICK_MAC_PREFIX)
        if len(address_bytes) != 4 or not (matched or (data[0] in (0x90, 0x95) and vendor_mac)):
            return None
        ip, model, ports = address_bytes, None, []

    try:
        address = IPv4Address(ip)
    except ValueError:
        return None
    if address.is_unspecified or address.is_multicast or int(address) == 0xFFFFFFFF:
        return None
    return AutoIPDevice(address, model, tuple(ports))


def discovery_addresses(
    interfaces: set[IPv4Interface], timeout: float, notice: Callable[[str], None] | None = None,
) -> dict[IPv4Address, AutoIPDevice]:
    request_id = os.urandom(4)
    all_hosts = "255.255.255.255"
    legacy = b"\x10\x00\x00\x00" + b"\xff" * 6 + request_id + b"\x00\x00"
    extended_header = b"\x10\x00\x00\x08" + b"\xff" * 6 + request_id
    requests = {(all_hosts, legacy)}
    for interface in interfaces:
        broadcast = str(interface.network.broadcast_address)
        adapter = interface.ip.packed + interface.netmask.packed
        requests.add((broadcast, legacy))
        requests.add((broadcast, extended_header + b"\x01\x02" + adapter))
        requests.add((all_hosts, extended_header + b"\x01\x02" + adapter))
        requests.add((all_hosts, extended_header + b"\x01\x00" + adapter))

    found: dict[IPv4Address, AutoIPDevice] = {}
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sock:
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_BROADCAST, 1)
        try:
            if sys.platform == "win32":
                sock.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
            sock.bind(("", DISCOVERY_PORT))
        except OSError:
            sock.bind(("", 0))
            if notice is not None:
                notice("El puerto UDP local 30718 no está disponible. Si SOPAS está buscando, termina esa búsqueda y vuelve a intentar.")

        sent = False
        for broadcast, telegram in requests:
            try:
                sock.sendto(telegram, (broadcast, DISCOVERY_PORT))
                sent = True
            except OSError:
                continue
        if not sent:
            if notice is not None:
                notice("No se pudo enviar la búsqueda UDP por los adaptadores de red.")
            return found

        end = time.monotonic() + timeout
        while (remaining := end - time.monotonic()) > 0:
            sock.settimeout(remaining)
            try:
                reply, _ = sock.recvfrom(8192)
            except socket.timeout:
                break
            except ConnectionResetError:
                continue
            device = parse_discovery_reply(reply, request_id)
            if device is not None:
                previous = found.get(device.ip)
                if previous is None or device.model or device.ports:
                    found[device.ip] = device
    return found


def sick_neighbors() -> set[IPv4Address]:
    if sys.platform == "win32":
        command = ["arp.exe", "-a"]
        flags = subprocess.CREATE_NO_WINDOW
    elif sys.platform.startswith("linux"):
        command = ["ip", "-4", "neigh", "show"]
        flags = 0
    else:
        return set()
    try:
        result = subprocess.run(
            command, capture_output=True, text=True, errors="replace", check=True, timeout=2, creationflags=flags,
        )
    except (OSError, subprocess.SubprocessError):
        return set()
    addresses = set()
    for line in result.stdout.splitlines():
        fields = line.split()
        for field in fields[1:]:
            if sick_mac(field):
                with suppress(ValueError):
                    addresses.add(IPv4Address(fields[0]))
                break
    return addresses


def read_model(value: bytes | None, binary: bool) -> str | None:
    if not value:
        return None
    if binary:
        length = int.from_bytes(value[:2], "big")
        model = value[2:2 + length]
    else:
        size, _, rest = value.partition(b" ")
        length = int(size, 16)
        model = rest[:length]
    if length > 0 and len(model) == length and model.isascii():
        name = model.decode("ascii").strip()
        if name and name.isprintable():
            return name
    return None


async def identify_sensor(ip: str, port: int) -> DiscoveredSensor | None:
    for binary in cola_dialects(port):
        try:
            async with asyncio.timeout(1.2):
                reader, writer = await asyncio.open_connection(ip, port)
        except (OSError, TimeoutError):
            return None
        connection = ColaConnection(reader, writer, binary)
        try:
            async with asyncio.timeout(0.9):
                for name in (b"DeviceIdent", b"DItype"):
                    model = read_model(await connection.read_variable(name), binary)
                    if model:
                        return DiscoveredSensor(ip, model, port, binary, "TCP")
        except (OSError, TimeoutError, asyncio.IncompleteReadError, asyncio.LimitOverrunError, ValueError):
            pass
        finally:
            await connection.close()
    return None


def discover_sensors(
    port: int, known_ips: tuple[str, ...] = (), notice: Callable[[str], None] | None = None,
) -> list[DiscoveredSensor]:
    try:
        interfaces = local_interfaces()
    except (OSError, subprocess.SubprocessError, ValueError):
        interfaces = set()
        if notice is not None:
            notice("No se pudieron enumerar los adaptadores IPv4 del PC.")
    if notice is not None and interfaces:
        notice("Adaptadores IPv4 del PC · " + ", ".join(map(str, sorted(interfaces))))

    announced = discovery_addresses(interfaces, 2.5, notice)
    neighbors = sick_neighbors()
    known = {IPv4Address(ip) for ip in known_ips}
    local_networks = {interface.network for interface in interfaces}
    candidates = sorted(known | announced.keys() | neighbors)
    if local_networks and notice is not None:
        outside = [ip for ip in sorted(known | announced.keys()) if not any(ip in net for net in local_networks)]
        if outside:
            notice("IP fuera de las subredes de los adaptadores del PC · " + ", ".join(map(str, outside)))

    async def identify(ip: IPv4Address) -> DiscoveredSensor | None:
        announcement = announced.get(ip)
        on_link = not local_networks or any(ip in network for network in local_networks)
        if on_link or ip in known:
            advertised = announcement.ports if announcement else ()
            ports = dict.fromkeys((port, *advertised, *COLA_PORTS)) if on_link else (port,)
            results = await asyncio.gather(*(identify_sensor(str(ip), candidate) for candidate in ports))
            for sensor in results:
                if sensor is not None:
                    return sensor
        if announcement is not None:
            return DiscoveredSensor(str(ip), announcement.model)
        if ip in neighbors:
            return DiscoveredSensor(str(ip), None, source="ARP")
        return None

    async def scan() -> list[DiscoveredSensor]:
        results = await asyncio.gather(*(identify(ip) for ip in candidates))
        return [sensor for sensor in results if sensor is not None]

    return asyncio.run(scan())
