"""IPv4 LAN scope and KDE Connect discovery sockets."""

import asyncio
import ipaddress
import socket
from collections.abc import Callable
from dataclasses import dataclass

import psutil

from duet.core._network import is_private_ipv4, select_network

DISCOVERY_PORT = 1716
CONTROL_PORTS = range(1716, 1765)
PAYLOAD_PORTS = range(1739, 1765)


@dataclass(frozen=True, slots=True)
class Lan:
    address: str
    subnet: ipaddress.IPv4Network

    @property
    def loopback(self) -> bool:
        return ipaddress.IPv4Address(self.address).is_loopback

    def allows(self, host: str) -> bool:
        try:
            address = ipaddress.IPv4Address(host)
        except ipaddress.AddressValueError:
            return False
        if self.loopback:
            return address.is_loopback
        return (
            is_private_ipv4(host)
            and address in self.subnet
            and address
            not in (self.subnet.network_address, self.subnet.broadcast_address)
        )


def select_lan(address: str | None) -> Lan:
    if address is not None and ipaddress.IPv4Address(address).is_loopback:
        return Lan(address, ipaddress.IPv4Network("127.0.0.0/8"))
    live = select_network(address)
    if live.profile == "public":
        raise ValueError("Switch to a trusted private network to start Companion")
    for interface, records in psutil.net_if_addrs().items():
        if interface != live.name:
            continue
        for record in records:
            if record.family == socket.AF_INET and record.address == live.address:
                if record.netmask:
                    subnet = ipaddress.IPv4Network(
                        f"{record.address}/{record.netmask}", strict=False
                    )
                    return Lan(live.address, subnet)
    raise ValueError("The private network has no IPv4 subnet")


def enable_keepalive(sock: asyncio.trsock.TransportSocket) -> None:
    sock.setsockopt(socket.SOL_SOCKET, socket.SO_KEEPALIVE, 1)
    for name, value in (
        ("TCP_KEEPIDLE", 30),
        ("TCP_KEEPINTVL", 10),
        ("TCP_KEEPCNT", 3),
    ):
        option = getattr(socket, name, None)
        if option is not None:
            try:
                sock.setsockopt(socket.IPPROTO_TCP, option, value)
            except OSError:
                # Availability depends on the operating system version.
                continue


class Discovery(asyncio.DatagramProtocol):
    def __init__(self, on_packet: Callable[[bytes, tuple[str, int]], None]) -> None:
        self._callback = on_packet

    def datagram_received(self, data: bytes, addr: tuple[str, int]) -> None:
        self._callback(data, addr)
