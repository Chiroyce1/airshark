from __future__ import annotations

import ipaddress
import queue
import threading
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any


def safe_int(val: Any, default: Any = 0) -> Any:
    """Cast val to int, returning default on None or parse failure."""
    if val is None:
        return default
    if isinstance(val, list):
        if not val:
            return default
        val = val[0]
    if isinstance(val, (int, float)):
        return int(val)
    try:
        s = str(val).strip()
        if not s:
            return default
        try:
            return int(s, 0)
        except ValueError:
            return int(s, 10)
    except ValueError:
        return default

def is_unicast_mac(mac: str) -> bool:
    """Return True if mac is a valid unicast MAC address."""
    if not mac or mac == "ff:ff:ff:ff:ff:ff":
        return False
    try:
        # Check Least Significant Bit of the first octet
        return (int(mac.split(":")[0], 16) & 1) == 0
    except (ValueError, IndexError):
        return False


def decode_ssid(ssid_str: Any) -> str:
    """Decode a colon-separated hex SSID (tshark EK format) to plain UTF-8."""
    if not ssid_str:
        return ""
    if isinstance(ssid_str, list):
        for s in ssid_str:
            decoded = decode_ssid(s)
            if decoded:
                return decoded
        return ""
    if ":" in ssid_str:
        parts = ssid_str.split(":")
        if all(
            len(p) == 2 and all(c in "0123456789abcdefABCDEF" for c in p) for p in parts
        ):
            try:
                return (
                    bytes.fromhex("".join(parts))
                    .decode("utf-8", errors="replace")
                    .replace("\x00", "")
                )
            except ValueError:
                pass
    return str(ssid_str)


def is_local_ip(ip: str) -> bool:
    """Return True if ip is a private, loopback, or link-local address."""
    if not ip:
        return False
    try:
        addr = ipaddress.ip_address(ip)
        return addr.is_private or addr.is_loopback or addr.is_link_local
    except ValueError:
        return False


class Packet:
    """Parsed view of a single tshark JSON-EK record.

    Tshark emits one JSON object per packet when run with `-T ek`.
    This class extracts the most useful fields from that structure into
    typed attributes so the rest of the codebase never touches raw dicts.
    """

    def __init__(self, raw_data: dict[str, Any]):
        self.raw = raw_data
        self.layers = raw_data.get("layers", {})

        # Timestamp -- EK metadata is epoch milliseconds
        self.timestamp = datetime.now(tz=timezone.utc)
        ts_str = raw_data.get("timestamp")
        if ts_str:
            try:
                self.timestamp = datetime.fromtimestamp(
                    safe_int(ts_str) / 1000.0, tz=timezone.utc
                )
            except (OSError, OverflowError, ValueError):
                pass

        # Frame
        frame = self.layers.get("frame", {})
        self.frame_number = safe_int(frame.get("frame_frame_number"))
        self.frame_len = safe_int(frame.get("frame_frame_len"))
        self.protocols = frame.get("frame_frame_protocols", "")
        self.interface = frame.get("frame_frame_interface_name", "")

        # Ethernet
        eth = self.layers.get("eth", {})
        self.eth_src = eth.get("eth_eth_src")
        self.eth_dst = eth.get("eth_eth_dst")

        # Loopback
        null = self.layers.get("null", {})
        self.null_family = safe_int(null.get("null_null_family"), None)

        # IP
        ip = self.layers.get("ip", {})
        self.ip_src = ip.get("ip_ip_src")
        self.ip_dst = ip.get("ip_ip_dst")
        self.ip_proto = safe_int(ip.get("ip_ip_proto"), None)

        # IPv6
        ipv6 = self.layers.get("ipv6", {})
        self.ipv6_src = ipv6.get("ipv6_ipv6_src")
        self.ipv6_dst = ipv6.get("ipv6_ipv6_dst")
        self.ipv6_next = safe_int(ipv6.get("ipv6_ipv6_nxt"), None)

        # TCP
        tcp = self.layers.get("tcp", {})
        self.tcp_srcport = safe_int(tcp.get("tcp_tcp_srcport"), None)
        self.tcp_dstport = safe_int(tcp.get("tcp_tcp_dstport"), None)
        self.tcp_seq = safe_int(tcp.get("tcp_tcp_seq"), None)
        self.tcp_ack = safe_int(tcp.get("tcp_tcp_ack"), None)
        self.tcp_flags = tcp.get("tcp_tcp_flags")
        self.tcp_len = safe_int(tcp.get("tcp_tcp_len"), 0)

        # UDP
        udp = self.layers.get("udp", {})
        self.udp_srcport = safe_int(udp.get("udp_udp_srcport"), None)
        self.udp_dstport = safe_int(udp.get("udp_udp_dstport"), None)
        self.udp_len = safe_int(udp.get("udp_udp_length"), 0)

        # HTTP
        http = self.layers.get("http", {})
        self.http_host = http.get("http_http_host")

        # TLS -- extract SNI from whichever key carries extensions_server_name
        tls = self.layers.get("tls", {})
        self.tls_sni = None
        for k, v in tls.items():
            if "extensions_server_name" in k:
                self.tls_sni = str(v[0]) if isinstance(v, list) and v else str(v)
                break

        # DNS
        dns = self.layers.get("dns", {})
        self.dns_id = dns.get("dns_dns_id")
        self.dns_is_response = dns.get("dns_dns_flags_response") == "1"
        self.dns_queries: list[str] = []
        self.dns_answers: list[str] = []
        for k, v in dns.items():
            if "dns_qry_name" in k:
                self._extend_str_list(self.dns_queries, v)
            elif any(key in k for key in ("dns_resp_name", "dns_txt", "dns_a")):
                self._extend_str_list(self.dns_answers, v)

        # 802.11 WLAN
        wlan = self.layers.get("wlan", {})
        wlan_mgt = self.layers.get("wlan_wlan_mgt", {}) or self.layers.get(
            "wlan_mgt", {}
        )
        self.wlan_sa = wlan.get("wlan_wlan_sa")
        self.wlan_da = wlan.get("wlan_wlan_da")
        self.wlan_bssid = wlan.get("wlan_wlan_bssid")
        ssid_raw = wlan_mgt.get("wlan_wlan_ssid") or wlan.get("wlan_wlan_ssid")
        self.wlan_ssid = decode_ssid(ssid_raw) if ssid_raw else None
        self.wlan_type_subtype = wlan.get("wlan_wlan_fc_type_subtype")

        # Radio (RSSI / channel)
        radio = self.layers.get("wlan_radio", {})
        self.wlan_signal = safe_int(radio.get("wlan_radio_wlan_radio_signal_dbm"), None)
        self.wlan_channel = safe_int(radio.get("wlan_radio_wlan_radio_channel"), None)

        # EAPOL
        self.is_eapol = False
        self.eapol_msg_num = None
        for layer_name, layer_data in self.layers.items():
            if "eapol" in layer_name.lower():
                self.is_eapol = True
                if isinstance(layer_data, dict):
                    for k, v in layer_data.items():
                        if "msgnr" in k.lower():
                            self.eapol_msg_num = safe_int(v, None)
                            break
                break

    @staticmethod
    def _extend_str_list(target: list[str], v: Any) -> None:
        """Append string values from v (scalar, list, or dict) into target."""
        if isinstance(v, list):
            target.extend(str(x) for x in v if x)
        elif isinstance(v, dict):
            target.extend(str(sv) for sv in v.values())
        elif v:
            target.append(str(v))


@dataclass
class SessionState:
    """Thread-safe container for live capture metrics.

    ``process_packet`` is called from the background tshark reader thread.
    ``get_*_snapshot`` is called from the Textual UI thread.
    All shared state is guarded by ``_lock``.
    """

    access_points: dict[str, dict[str, Any]] = field(default_factory=dict)
    clients: dict[str, dict[str, Any]] = field(default_factory=dict)
    total_packets: int = 0
    decrypted_packets: int = 0
    last_channel: int | None = None
    _lock: threading.Lock = field(init=False, repr=False)
    _log_queue: queue.SimpleQueue = field(default_factory=queue.SimpleQueue, init=False, repr=False)

    def __post_init__(self):
        self._lock = threading.Lock()
        self._log_thread = threading.Thread(target=self._log_worker, daemon=True)
        self._log_thread.start()

    def _log_worker(self) -> None:
        while True:
            pkt = self._log_queue.get()
            if pkt is None:
                break
            self._write_log(pkt)

    def process_packet(self, pkt: Packet) -> None:
        with self._lock:
            self.total_packets += 1
            # Radiotap channel: where the radio actually was for this frame.
            if pkt.wlan_channel is not None:
                self.last_channel = pkt.wlan_channel

            if pkt.ip_src:
                self.decrypted_packets += 1
                self._log_queue.put(pkt)

            bssid = pkt.wlan_bssid
            if not is_unicast_mac(bssid):
                return

            ap = self.access_points.setdefault(
                bssid, {"SSID": None, "RSSI": None, "Packets": 0, "Channel": None}
            )
            ap["Packets"] += 1
            if pkt.wlan_ssid:
                ap["SSID"] = pkt.wlan_ssid
            if pkt.wlan_signal is not None:
                ap["RSSI"] = pkt.wlan_signal
            if pkt.wlan_channel is not None:
                ap["Channel"] = pkt.wlan_channel

            # Track EAPOL handshake message numbers per client
            if pkt.is_eapol and pkt.eapol_msg_num is not None:
                client_mac = self._eapol_client(pkt, bssid)
                if client_mac:
                    self.clients.setdefault(
                        client_mac,
                        {
                            "AP BSSID": bssid,
                            "Packets": 0,
                            "Channel": None,
                            "eapol_msgs": set(),
                        },
                    )["eapol_msgs"].add(pkt.eapol_msg_num)

            # Unique clients participating in the frame
            client_macs = set()
            for m in (pkt.wlan_sa, pkt.wlan_da):
                if is_unicast_mac(m) and m != bssid:
                    client_macs.add(m)

            ts = safe_int(pkt.wlan_type_subtype, -1)
            # Associated frames: 0x08 (Data), 0x28 (QoS Data), 0x00/0x10/0x20/0x30 (Assoc/Reassoc)
            is_associated = ts in (0x08, 0x28, 0x00, 0x10, 0x20, 0x30)

            for mac in client_macs:
                cl = self.clients.setdefault(
                    mac,
                    {
                        "AP BSSID": bssid,
                        "Packets": 0,
                        "Channel": None,
                        "eapol_msgs": set(),
                    },
                )
                cl["Packets"] += 1
                if is_associated:
                    cl["AP BSSID"] = bssid
                if pkt.wlan_channel is not None:
                    cl["Channel"] = pkt.wlan_channel

    def get_access_points_snapshot(self) -> dict[str, dict[str, Any]]:
        with self._lock:
            return {k: dict(v) for k, v in self.access_points.items()}

    def get_clients_snapshot(self) -> dict[str, dict[str, Any]]:
        with self._lock:
            return {
                k: dict(v, eapol_msgs=set(v["eapol_msgs"]))
                for k, v in self.clients.items()
            }

    def get_last_channel(self) -> int | None:
        with self._lock:
            return self.last_channel

    # --- private helpers ---------------------------------------------------

    @staticmethod
    def _eapol_client(pkt: Packet, bssid: str) -> str | None:
        """Return the client MAC from an EAPOL frame (not the AP BSSID)."""
        if is_unicast_mac(pkt.wlan_sa) and pkt.wlan_sa != bssid:
            return pkt.wlan_sa
        if is_unicast_mac(pkt.wlan_da) and pkt.wlan_da != bssid:
            return pkt.wlan_da
        return None

    @staticmethod
    def _write_log(pkt: Packet) -> None:
        try:
            with open("airshark_decrypted.log", "a") as f:
                ts = pkt.timestamp.strftime("%Y-%m-%d %H:%M:%S")
                proto_info = f" ({pkt.protocols})" if pkt.protocols else ""
                dns_info = (
                    f" | DNS: {', '.join(pkt.dns_queries)}" if pkt.dns_queries else ""
                )
                f.write(f"[{ts}] {pkt.ip_src} -> {pkt.ip_dst}{proto_info}{dns_info}\n")
        except OSError as e:
            import sys

            print(
                f"[Warning] Could not write to airshark_decrypted.log: {e}",
                file=sys.stderr,
            )
