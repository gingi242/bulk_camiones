"""Descubrimiento AutoIP y consultas CoLa A para los sensores SICK."""

import asyncio
from contextlib import ExitStack
from dataclasses import dataclass
from ipaddress import IPv4Address, IPv4Interface
import json
import os
from select import select
import socket
import subprocess
import sys
import time


STX = b"\x02"
ETX = b"\x03"
DISCOVERY_PORT = 30718


@dataclass(frozen=True)
class DiscoveredSensor:
    ip: str
    model: str | None


async def read_variable(
    reader: asyncio.StreamReader, writer: asyncio.StreamWriter, name: bytes
) -> list[bytes]:
    writer.write(STX + b"sRN " + name + ETX)
    await writer.drain()
    while True:
        frame = await reader.readuntil(ETX)
        _, start, payload = frame[:-1].rpartition(STX)
        if not start:
            continue
        fields = payload.split()
        if fields[:2] == [b"sRA", name]:
            return fields[2:]
        if fields[:1] == [b"sFA"]:
            return []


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


def discovery_addresses(interfaces: set[IPv4Interface], timeout: float) -> set[IPv4Address]:
    # Formato AutoIP de SICK. Cada adaptador anuncia su propia dirección y máscara.
    sockets = {}
    found = set()
    with ExitStack() as stack:
        for interface in interfaces:
            sock = stack.enter_context(socket.socket(socket.AF_INET, socket.SOCK_DGRAM))
            request_id = os.urandom(4)
            telegram = (
                b"\x10\x00\x00\x08" + b"\xff" * 6 + request_id + b"\x01\x00"
                + interface.ip.packed + interface.netmask.packed
            )
            try:
                sock.setsockopt(socket.SOL_SOCKET, socket.SO_BROADCAST, 1)
                sock.bind((str(interface.ip), 0))
                sock.sendto(telegram, ("255.255.255.255", DISCOVERY_PORT))
            except OSError:
                continue
            sockets[sock] = request_id

        end = time.monotonic() + timeout
        while sockets and (remaining := end - time.monotonic()) > 0:
            ready, _, _ = select(list(sockets), [], [], remaining)
            for sock in ready:
                try:
                    reply, _ = sock.recvfrom(4096)
                except OSError:
                    continue
                tag = reply.find(b"EIPa")
                if sockets[sock] not in reply or tag < 0 or len(reply) < tag + 10:
                    continue
                address = IPv4Address(reply[tag + 6:tag + 10])
                if not (address.is_unspecified or address.is_multicast or int(address) == 0xFFFFFFFF):
                    found.add(address)
    return found


async def identify_sensor(ip: str, port: int) -> str | None:
    try:
        async with asyncio.timeout(1):
            reader, writer = await asyncio.open_connection(ip, port)
            try:
                fields = await read_variable(reader, writer, b"DeviceIdent")
                if len(fields) >= 2 and int(fields[0], 16) == len(fields[1]):
                    return fields[1].decode("ascii")
            finally:
                writer.close()
                await writer.wait_closed()
    except (OSError, TimeoutError, asyncio.IncompleteReadError, asyncio.LimitOverrunError, ValueError):
        return None
    return None


def discover_sensors(port: int, known_ips: tuple[str, ...] = ()) -> list[DiscoveredSensor]:
    try:
        interfaces = local_interfaces()
    except (OSError, subprocess.SubprocessError, ValueError):
        interfaces = set()
    announced = discovery_addresses(interfaces, 1.5)
    known = {IPv4Address(ip) for ip in known_ips}
    reachable = sorted(known | {
        ip for ip in announced if any(ip in interface.network for interface in interfaces)
    })

    async def identify() -> dict[IPv4Address, str | None]:
        models = await asyncio.gather(*(identify_sensor(str(ip), port) for ip in reachable))
        return dict(zip(reachable, models))

    models = asyncio.run(identify())
    return [
        DiscoveredSensor(str(ip), models.get(ip))
        for ip in sorted(announced | {ip for ip in known if models.get(ip)})
    ]
