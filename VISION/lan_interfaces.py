"""Discover active physical LAN interfaces without DNS, probes or route guessing."""
import json
import os
import socket
import struct
import subprocess
import sys
from ipaddress import IPv4Address, IPv4Interface, IPv4Network
from pathlib import Path


_PRIVATE = tuple(IPv4Network(n) for n in ("10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16"))

# Only export ASCII address, prefix and adapter properties. Avoid parsing localized
# names or passing device/user-controlled strings to another command.
_WINDOWS_QUERY = r"""
$ErrorActionPreference = 'Stop'
$ProgressPreference = 'SilentlyContinue'
$adapters = @{}
foreach ($nic in (Get-NetAdapter -Physical)) {
    $adapters[$nic.InterfaceIndex] = $nic
}
$rows = @(foreach ($ip in (Get-NetIPAddress -AddressFamily IPv4 -PolicyStore ActiveStore -Type Unicast -AddressState Preferred -SkipAsSource $false)) {
    $nic = $adapters[$ip.InterfaceIndex]
    if ($null -eq $nic) { continue }
    [PSCustomObject]@{
        ip = $ip.IPAddress
        prefix = [int]$ip.PrefixLength
        active = ($nic.Status -eq 'Up' -and $nic.MediaConnectionState -eq 'Connected')
        hardware = ($nic.HardwareInterface -eq $true -and $nic.Virtual -eq $false)
        bus = ($nic.PnPDeviceID -split '\\')[0]
        type = [int]$nic.InterfaceType
        medium = [int]$nic.NdisPhysicalMedium
    }
})
ConvertTo-Json -Compress -InputObject $rows
"""


def _windows_interfaces():
    root = os.environ.get("SystemRoot")
    if not root:
        return
    shell = Path(root) / "System32" / "WindowsPowerShell" / "v1.0" / "powershell.exe"
    result = subprocess.run(
        [str(shell), "-NoLogo", "-NoProfile", "-NonInteractive", "-Command", _WINDOWS_QUERY],
        stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
        check=True, timeout=6, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )
    rows = json.loads(result.stdout)
    if not isinstance(rows, list):
        return
    for row in rows:
        if not isinstance(row, dict) or row.get("hardware") is not True or row.get("active") is not True:
            continue
        if str(row.get("bus")).upper() not in ("PCI", "USB", "SD", "ACPI", "PCMCIA"):
            continue
        # IANA ifType and NDIS physical medium: Ethernet or 802.11.
        if (row.get("type"), row.get("medium")) in ((6, 14), (71, 9), (71, 1)):
            yield row.get("ip"), row.get("prefix")


def _linux_hardware(nic):
    device = nic / "device"
    return (
        device.is_dir() and device.joinpath("subsystem").resolve(strict=True).name in ("pci", "usb", "sdio")
        and device.joinpath("driver").resolve(strict=True).name not in ("vmxnet3", "virtio_net", "hv_netvsc")
        and (nic / "type").read_text().strip() == "1"  # ARPHRD_ETHER, including Wi-Fi
        and (nic / "operstate").read_text().strip() == "up"
        and (nic / "carrier").read_text().strip() == "1"
    )


def _linux_interfaces():
    # Linux SIOCGIFADDR/SIOCGIFNETMASK return the primary IPv4 only.
    import fcntl

    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sock:
        for _, name in socket.if_nameindex():
            try:
                if not _linux_hardware(Path("/sys/class/net") / name):
                    continue
                request = struct.pack("256s", os.fsencode(name))
                addr = fcntl.ioctl(sock.fileno(), 0x8915, request)[20:24]
                mask = fcntl.ioctl(sock.fileno(), 0x891B, request)[20:24]
                bits = int(IPv4Address(mask))
                prefix = bits.bit_count()
                if bits == int(IPv4Network((0, prefix)).netmask):
                    yield str(IPv4Address(addr)), prefix
            except (OSError, ValueError):
                continue  # An interface can disappear mid-enumeration.


def discover_interfaces() -> list[tuple[str, int]]:
    """Return (host IPv4, CIDR prefix) pairs. On failure, allow no LAN interfaces."""
    if sys.platform == "win32":
        source = _windows_interfaces
    elif sys.platform.startswith("linux"):
        source = _linux_interfaces
    else:
        return []
    result = []
    try:
        for ip, prefix in source():
            if not isinstance(ip, str) or type(prefix) is not int or not 1 <= prefix <= 30:
                continue
            try:
                interface = IPv4Interface((ip, prefix))
            except ValueError:
                continue
            network = interface.network
            if interface.ip in (network.network_address, network.broadcast_address):
                continue
            if any(network.subnet_of(block) for block in _PRIVATE) and (ip, prefix) not in result:
                result.append((ip, prefix))
    except (OSError, ValueError, ImportError, subprocess.SubprocessError):
        return []
    return result
