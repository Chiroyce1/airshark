from __future__ import annotations

import os
import signal
import subprocess
import sys
import threading
import time
from collections.abc import Callable

try:
    import orjson as json
except ImportError:
    import json

from .models import Packet


class CaptureSession:
    """Spawns tshark with -w (pcap) and -T ek (JSON stdout) simultaneously.

    Three daemon threads run in the background:
      - ``_read_stderr``: surfaces tshark errors to stderr.
      - ``_parse_loop``:  parses EK JSON lines and invokes ``callback`` per packet.
      - ``_signal_monitor_ready``: calls ``on_monitor_ready`` once monitor
        mode is live.
    """

    def __init__(
        self,
        interface: str,
        monitor_mode: bool,
        output_file: str,
        callback: Callable[[Packet], None],
        ssid: str | None = None,
        password: str | None = None,
        app_notify: Callable[[str], None] | None = None,
        on_monitor_ready: Callable[[], None] | None = None,
    ):
        self.interface = interface
        self.monitor_mode = monitor_mode
        self.output_file = output_file
        self.callback = callback
        self.ssid = ssid
        self.password = password
        self.app_notify = app_notify
        self.on_monitor_ready = on_monitor_ready
        self.monitor_ready = threading.Event()
        self._monitor_ready_lock = threading.Lock()
        self.process: subprocess.Popen | None = None
        self._pipeline: list[subprocess.Popen] = []
        self.stop_requested = False

    def start(self) -> None:
        self._prepare_output_file()

        is_pipe = self.output_file.endswith((".pipe", ".fifo"))
        
        if is_pipe:
            dumpcap_cmd = ["dumpcap", "-P", "-q", "-i", self.interface]
            if self.monitor_mode:
                dumpcap_cmd.append("-I")
            dumpcap_cmd += ["-w", "-"]
                
            tshark_cmd = ["tshark", "-r", "-", "-T", "ek", "-l"]
            if self.ssid and self.password:
                pwd_e = self.password.replace('\\', '\\\\').replace('"', '\\"')
                ssid_e = self.ssid.replace('\\', '\\\\').replace('"', '\\"')
                tshark_cmd += [
                    "-o", "wlan.enable_decryption:TRUE",
                    "-o", f'uat:80211_keys:"wpa-pwd","{pwd_e}:{ssid_e}"',
                ]
                
            try:
                p1 = subprocess.Popen(dumpcap_cmd, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
                p2 = subprocess.Popen(["tee", self.output_file], stdin=p1.stdout, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
                self.process = subprocess.Popen(
                    tshark_cmd,
                    stdin=p2.stdout,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.PIPE,
                    text=True,
                    encoding="utf-8",
                    errors="replace",
                    bufsize=1,
                )
                self._pipeline = [p1, p2, self.process]
                if p1.stdout: p1.stdout.close()
                if p2.stdout: p2.stdout.close()
            except FileNotFoundError:
                print("Wireshark tools not found in PATH.", file=sys.stderr)
                sys.exit(1)
        else:
            cmd = ["tshark", "-i", self.interface]
            if self.monitor_mode:
                cmd.append("-I")
            if self.ssid and self.password:
                pwd_e = self.password.replace('\\', '\\\\').replace('"', '\\"')
                ssid_e = self.ssid.replace('\\', '\\\\').replace('"', '\\"')
                cmd += [
                    "-o",
                    "wlan.enable_decryption:TRUE",
                    "-o",
                    f'uat:80211_keys:"wpa-pwd","{pwd_e}:{ssid_e}"',
                ]
            cmd += ["-w", self.output_file, "-T", "ek", "-l"]
    
            try:
                self.process = subprocess.Popen(
                    cmd,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.PIPE,
                    text=True,
                    encoding="utf-8",
                    errors="replace",
                    bufsize=1,
                )
                self._pipeline = [self.process]
            except FileNotFoundError:
                print("tshark not found in PATH.", file=sys.stderr)
                sys.exit(1)

        threading.Thread(target=self._read_stderr, daemon=True).start()
        threading.Thread(target=self._parse_loop, daemon=True).start()
        threading.Thread(target=self._signal_monitor_ready, daemon=True).start()

    def stop(self) -> None:
        self.stop_requested = True
        for p in getattr(self, "_pipeline", []):
            if p:
                try:
                    p.send_signal(signal.SIGINT)
                    p.wait(timeout=1.5)
                except subprocess.TimeoutExpired:
                    p.kill()
                except ProcessLookupError:
                    pass

    # --- private -----------------------------------------------------------

    def _prepare_output_file(self) -> None:
        """Create a named pipe in place of a regular file when requested."""
        if not self.output_file.endswith((".pipe", ".fifo")):
            return
            
        import stat
        if os.path.exists(self.output_file):
            mode = os.stat(self.output_file).st_mode
            if stat.S_ISFIFO(mode):
                # It's already a pipe! Do not delete it, just use it.
                msg = f"[!] Attached to existing named pipe: {self.output_file}"
                if self.app_notify:
                    self.app_notify(msg)
                print(msg, file=sys.stderr)
                return
            else:
                try:
                    os.unlink(self.output_file)
                except OSError as e:
                    print(
                        f"[Warning] Could not remove existing file {self.output_file}: {e}",
                        file=sys.stderr,
                    )
        try:
            os.mkfifo(self.output_file)
            msg = f"[!] Created named pipe ({self.output_file}). You MUST attach a reader before capturing starts!"
            if self.app_notify:
                self.app_notify(msg)
            print(msg, file=sys.stderr)
        except OSError as e:
            print(
                f"[Warning] Could not create named pipe {self.output_file}: {e}",
                file=sys.stderr,
            )

    def _read_stderr(self) -> None:
        if not self.process or not self.process.stderr:
            return
        error_keywords = ("error", "denied", "failed", "unable")
        for line in self.process.stderr:
            stripped = line.strip()
            if not stripped:
                continue
            lower = stripped.lower()
            if "capturing on" in lower:
                self._notify_monitor_ready()
            if any(w in lower for w in error_keywords):
                print(f"[tshark] {stripped}", file=sys.stderr)

    def _signal_monitor_ready(self) -> None:
        """Notify once on tshark's "Capturing on" line, or after 1.5 s.

        The fallback covers the pipe path, where dumpcap's stderr isn't read.
        """
        deadline = time.monotonic() + 1.5
        while (
            not self.monitor_ready.is_set()
            and not self.stop_requested
            and time.monotonic() < deadline
        ):
            time.sleep(0.05)
        if not self.stop_requested:
            self._notify_monitor_ready()

    def _notify_monitor_ready(self) -> None:
        with self._monitor_ready_lock:
            if self.monitor_ready.is_set():
                return
            self.monitor_ready.set()
        if self.on_monitor_ready:
            try:
                self.on_monitor_ready()
            except Exception as e:  # noqa: BLE001 — callback is app-owned
                print(
                    f"[Warning] monitor-ready callback failed: {e}",
                    file=sys.stderr,
                )

    def _parse_loop(self) -> None:
        if not self.process or not self.process.stdout:
            return
        for line in self.process.stdout:
            if self.stop_requested:
                break
            line = line.strip()
            if not line or line.startswith('{"index":'):
                continue
            try:
                raw_data = json.loads(line)
                if "layers" not in raw_data:
                    continue
                pkt = Packet(raw_data)
                # signal_dbm == 0 means the adapter/driver did not report RSSI -- skip
                if pkt.wlan_signal == 0:
                    continue
                self.callback(pkt)
            except json.JSONDecodeError:
                continue
            except Exception as e:  # noqa: BLE001 — unknown packet structure; must not crash capture thread
                print(f"[Parser Error] {type(e).__name__}: {e}", file=sys.stderr)
