"""IPv4 console access. Evaluate the TCP peer against the receiving interface."""
import json
import os
import threading
import time
from ipaddress import IPv4Address, IPv4Interface
from pathlib import Path
from uuid import uuid4

from lan_interfaces import discover_interfaces


class AccessConflict(ValueError):
    pass


def _device(address, network):
    return address in network and address not in (network.network_address, network.broadcast_address)


def _validate(data):
    mode = data.get("mode")
    ips = data.get("allowed_ips", [])
    if mode not in ("local", "lan", "allowlist") or not isinstance(ips, list):
        raise ValueError("请选择有效的访问模式和设备列表")
    if len(ips) > 256 or (mode == "allowlist") != bool(ips):
        raise ValueError("指定设备模式需要填写 1 至 256 个 IPv4 地址，其他模式请清空列表")
    if not all(isinstance(ip, str) for ip in ips):
        raise ValueError("设备地址应为 IPv4 字符串")
    try:
        addresses = tuple(dict.fromkeys(IPv4Address(ip.strip()) for ip in ips))
    except ValueError:
        raise ValueError("请每行填写一个完整的 IPv4 地址") from None
    return mode, addresses


class LanAccess:
    def __init__(self, binding, path, discover=discover_interfaces):
        self.host, self.port = binding[:2]
        self.path = Path(path)
        self.discover = discover
        self.lock = threading.RLock()
        self._interfaces = ()
        self._expires = 0
        self.warning = ""
        self.revision = uuid4().hex
        try:
            saved = json.loads(self.path.read_text(encoding="utf-8-sig"))
            if not isinstance(saved, dict):
                raise ValueError
            self.mode, self.allowed = _validate(saved)
        except FileNotFoundError:
            self.mode, self.allowed = "lan", ()
        except (OSError, ValueError):
            self.mode, self.allowed = "local", ()
            self.warning = "访问配置无效，已限制为仅本机。请核对设置并重新保存。"

    def _networks(self):
        # Avoid a PowerShell process per image, request or event stream tick.
        if IPv4Address(self.host).is_loopback:
            return ()
        if time.monotonic() >= self._expires:
            rows = self.discover()
            self._interfaces = tuple(
                IPv4Interface((ip, prefix)) for ip, prefix in rows
                if self.host in ("0.0.0.0", ip)
            )
            self._expires = time.monotonic() + (30 if self._interfaces else 5)
        return self._interfaces

    def can_edit(self, peer, destination):
        if IPv4Address(destination).is_loopback:
            return IPv4Address(peer).is_loopback
        # A specific --host binding has no loopback socket. Only the host
        # itself, connecting from the bound address, can administer it.
        return self.host == destination == peer

    def permits(self, peer, destination):
        if self.can_edit(peer, destination):
            return True
        with self.lock:
            if self.mode == "local":
                return False
            address = IPv4Address(peer)
            if self.mode == "allowlist" and address not in self.allowed:
                return False
            return any(str(nic.ip) == destination and _device(address, nic.network)
                       for nic in self._networks())

    def describe(self, peer, destination):
        editable = self.can_edit(peer, destination)
        with self.lock:
            networks = self._networks()
            loopback = IPv4Address(self.host).is_loopback
            message = self.warning
            if loopback:
                message = message or "启动参数仅绑定本机。要允许局域网访问，请取消主机地址覆盖并重启。"
            elif not networks:
                message = message or "未检测到可用的物理局域网接口，当前仅本机可用。"
            elif self.mode == "allowlist" and not any(
                _device(ip, nic.network) for nic in networks for ip in self.allowed
            ):
                message = "指定设备均不在当前网段，请核对地址。"
            result = {
                "ok": True, "mode": self.mode, "message": message,
                "can_edit": editable, "client_ip": peer,
                "local_url": f"http://{self.host if loopback else '127.0.0.1'}:{self.port}"
                             if loopback or self.host == "0.0.0.0" else None,
                "networks": [{"address": str(nic.ip), "cidr": str(nic.network),
                              "url": f"http://{nic.ip}:{self.port}"} for nic in networks
                             if editable or str(nic.ip) == destination],
            }
            if editable:
                result.update(allowed_ips=[str(ip) for ip in self.allowed], revision=self.revision)
            return result

    def save(self, data, peer, destination):
        if not self.can_edit(peer, destination):
            raise PermissionError("访问设置只能在服务端本机修改")
        with self.lock:
            if data.get("revision") != self.revision:
                raise AccessConflict("设置已更新，请重新读取后再保存")
            mode, addresses = _validate(data)
            if addresses:
                networks = self._networks()
                for ip in addresses:
                    if any(ip == nic.ip for nic in networks) or not any(
                        _device(ip, nic.network) for nic in networks
                    ):
                        raise ValueError(f"{ip} 不是当前直连网段内的其他设备地址")
            state = {"mode": mode, "allowed_ips": [str(ip) for ip in addresses]}
            # Persist first. A full disk or a read-only directory must not
            # leave policy and UI disagreeing about what was actually saved.
            self.path.parent.mkdir(parents=True, exist_ok=True)
            tmp = self.path.with_name(self.path.name + ".tmp")
            tmp.write_text(json.dumps(state, indent=2) + "\n", encoding="utf-8")
            os.replace(tmp, self.path)
            self.mode, self.allowed = mode, addresses
            self.revision = uuid4().hex
            self.warning = ""
            return self.describe(peer, destination)
