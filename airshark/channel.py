from __future__ import annotations

"""Wi-Fi channel control and single-band channel hopping for macOS.

macOS / CoreWLAN hard constraint
---------------------------------
A Wi-Fi adapter has one radio. CoreWLAN's ``setWLANChannel_error_`` can only
retune within the band the radio is already operating in. Attempting to hop
*across* bands (e.g. alternating 2.4 GHz and 5 GHz channels) is not supported:
calls may return success but the radio silently stays on the original band.
This is a hardware/firmware limitation, not a software bug.

AirShark therefore enforces single-band hopping. The ``--band`` flag selects
which band to sweep; channels within that band are then rotated in order.
"""

import sys
import threading
import time
from contextlib import nullcontext

# ---------------------------------------------------------------------------
# Fallback channel lists — used ONLY when CoreWLAN is unavailable (tests, CI)
# At runtime on macOS the hardware is queried via query_hardware_channels().
# ---------------------------------------------------------------------------
_FALLBACK_2G = [1, 2, 3, 4, 5, 6, 7, 8, 9, 10, 11, 12, 13]
_FALLBACK_5G = [
    36,
    40,
    44,
    48,
    52,
    56,
    60,
    64,
    100,
    104,
    108,
    112,
    116,
    120,
    124,
    128,
    132,
    136,
    140,
    144,
    149,
    153,
    157,
    161,
    165,
]

# Band keys used throughout the codebase
BAND_2G = "2.4"
BAND_5G = "5"
BAND_6G = "6"  # Wi-Fi 6E / Wi-Fi 7 only

try:
    import CoreWLAN
    import objc

    _HAS_COREWLAN = True
except ImportError:
    objc = None  # type: ignore[assignment]
    _HAS_COREWLAN = False


def _pool():
    """Autorelease pool on macOS; no-op elsewhere.

    CoreWLAN methods return autoreleased ObjC objects. On a background thread
    there is no run loop to drain them, so we must drain explicitly after each
    hop. Falls back to a nullcontext when CoreWLAN is unavailable (e.g. tests).
    """
    return objc.autorelease_pool() if objc is not None else nullcontext()


def query_hardware_channels() -> dict[str, list[int]]:
    """Return the adapter's supported channels, grouped by band.

    Queries CoreWLAN directly so the result is accurate regardless of Wi-Fi
    generation (5 / 6 / 6E / 7). Falls back to static lists when CoreWLAN is
    unavailable.

    Returns:
        dict with keys ``"2.4"``, ``"5"``, ``"6"`` → sorted channel number lists.
    """
    if not _HAS_COREWLAN:
        return {BAND_2G: list(_FALLBACK_2G), BAND_5G: list(_FALLBACK_5G), BAND_6G: []}
    try:
        client = CoreWLAN.CWWiFiClient.sharedWiFiClient()
        iface = client.interface() if client else None
        supported = iface.supportedWLANChannels() if iface else None
        if not supported:
            raise RuntimeError("supportedWLANChannels() returned nothing")

        bands: dict[str, list[int]] = {BAND_2G: [], BAND_5G: [], BAND_6G: []}
        seen: set[tuple[int, int]] = set()

        for ch in supported:
            num = ch.channelNumber()
            band_enum = int(ch.channelBand())
            # CoreWLAN band enum: 1 = 2.4 GHz, 2 = 5 GHz, 3 = 6 GHz
            key = {1: BAND_2G, 2: BAND_5G, 3: BAND_6G}.get(band_enum)
            if key and (band_enum, num) not in seen:
                bands[key].append(num)
                seen.add((band_enum, num))

        for channel_list in bands.values():
            channel_list.sort()

        return bands

    except Exception as e:  # noqa: BLE001 — ObjC runtime exceptions are not typed
        print(
            f"[Warning] Could not query hardware channels from CoreWLAN: {e}. "
            "Falling back to static channel lists.",
            file=sys.stderr,
        )
        return {BAND_2G: list(_FALLBACK_2G), BAND_5G: list(_FALLBACK_5G), BAND_6G: []}


def get_active_interface() -> str:
    """Return the currently active Wi-Fi interface name (e.g., en0, en1)."""
    if not _HAS_COREWLAN:
        return "en0"
    try:
        client = CoreWLAN.CWWiFiClient.sharedWiFiClient()
        if client:
            iface = client.interface()
            if iface:
                return iface.interfaceName()
    except Exception:
        pass
    return "en0"



def set_channel(channel: int, iface=None) -> tuple[bool, str]:
    """Lock the macOS Wi-Fi interface to ``channel`` via CoreWLAN.

    Returns a (success, message) tuple.
    Typically needs to run as root or with the Wi-Fi entitlement.

    Note: only call this with channels within the band the radio is already
    operating in. Cross-band switches via this API are unreliable.
    """
    if not _HAS_COREWLAN:
        return False, "CoreWLAN unavailable. Install pyobjc-framework-CoreWLAN."
    try:
        if iface is None:
            client = CoreWLAN.CWWiFiClient.sharedWiFiClient()
            if not client:
                return False, "Could not acquire CWWiFiClient instance."
            iface = client.interface()
            if not iface:
                return False, "No active Wi-Fi interface found."

        supported = iface.supportedWLANChannels()
        if not supported:
            return False, "Could not query supported channels."

        matches = [ch for ch in supported if ch.channelNumber() == channel]
        if not matches:
            return False, f"Channel {channel} is not supported by this hardware."

        # Prefer the narrowest channel width available for the target number (DFS avoidance)
        target_ch = min(matches, key=lambda ch: ch.channelWidth())
        
        for _ in range(3):
            success, error = iface.setWLANChannel_error_(target_ch, None)
            if success:
                return True, f"Locked to channel {channel}"
            time.sleep(0.02)
            
        err_str = str(error) if error else "Unknown CoreWLAN error"
        return False, f"Failed to set channel {channel}: {err_str}"
    except Exception as e:  # noqa: BLE001 — CoreWLAN/ObjC runtime exceptions are not typed
        return False, f"CoreWLAN exception on channel {channel}: {e}"


def lock_channel_silent(channel: int, iface=None) -> None:
    set_channel(channel, iface)


def lock_channel_verbose(channel: int, iface=None) -> None:
    success, msg = set_channel(channel, iface)
    prefix = "[ ok ]" if success else "[ !! ]"
    print(f"{prefix} {msg}")


def reconnect_wifi(iface_name: str = "en0") -> None:
    """Attempt to restore normal Wi-Fi connection by bouncing the interface power.
    This forces macOS's Wi-Fi agent to automatically rejoin the preferred network.
    """
    if not _HAS_COREWLAN:
        return
    try:
        client = CoreWLAN.CWWiFiClient.sharedWiFiClient()
        if client:
            iface = client.interfaceWithName_(iface_name) if iface_name else client.interface()
            if iface:
                iface.setPower_error_(False, None)
                time.sleep(0.5)
                iface.setPower_error_(True, None)
    except Exception as e:
        print(f"[Warning] Could not restart Wi-Fi: {e}", file=sys.stderr)


class ChannelHopper(threading.Thread):
    """Background thread that sweeps Wi-Fi channels within a single band.

    **Why single-band only?**
    CoreWLAN's ``setWLANChannel_error_`` cannot reliably retune the radio
    across frequency bands (2.4 GHz ↔ 5 GHz ↔ 6 GHz). The hardware radio
    operates on one band at a time; cross-band calls may return success but
    leave the radio on its original frequency. AirShark therefore restricts
    hopping to a single band at a time to guarantee correctness.

    Channel lists are sourced from the adapter via ``query_hardware_channels()``
    at construction time, so the hopper is always accurate for the actual
    hardware regardless of Wi-Fi generation.

    Args:
        band:           Which band to sweep (``"2.4"``, ``"5"``, or ``"6"``).
                        Pass ``None`` to lock to ``single_channel`` only.
        single_channel: Channel number to lock to in single-channel mode.
        interval:       Dwell time in seconds per channel when hopping.
    """

    def __init__(
        self,
        band: str | None,
        single_channel: int = 6,
        interval: float = 2.0,
    ):
        super().__init__(daemon=True)
        self.single_channel = single_channel
        self.interval = interval
        self._stop_evt = threading.Event()
        self._changed_evt = threading.Event()
        self.ready = threading.Event()
        self._lock = threading.Lock()
        self._channels: list[int] = []
        self._idx = 0
        self._current_ch = None

        # Query hardware once at startup
        self._hw = query_hardware_channels()
        self.available_bands: list[str] = [
            b for b in (BAND_2G, BAND_5G, BAND_6G) if self._hw[b]
        ]

        self._pause_until = 0.0
        self._manual_paused = False
        
        inferred_band = band
        if band is None:
            self._manual_paused = True
            for b, chs in self._hw.items():
                if single_channel in chs:
                    inferred_band = b
                    break

        self._band = inferred_band
        self._apply_band(inferred_band, start_channel=single_channel)

    def _apply_band(self, band: str | None, start_channel: int | None = None) -> None:
        """Set the channel list from hardware data for the requested band."""
        new_channels = []
        if band is None:
            new_channels = [start_channel or self.single_channel]
        else:
            if self._hw.get(band):
                new_channels.extend(list(self._hw[band]))
            else:
                print(
                    f"[Warning] Band {band!r} not supported by this adapter. "
                    f"Available: {self.available_bands}.",
                    file=sys.stderr,
                )
            
            if not new_channels:
                print("No valid bands selected. Falling back to single-channel mode.", file=sys.stderr)
                new_channels = [start_channel or self.single_channel]
                band = None
                
        with self._lock:
            self._band = band
            self._channels = new_channels
            if start_channel is not None and start_channel in new_channels:
                self._idx = new_channels.index(start_channel)
            else:
                self._idx = 0
            
        self._changed_evt.set()

    @property
    def band(self) -> str | None:
        return self._band

    @property
    def mode(self) -> str:
        """Human-readable mode string for display."""
        return f"{self._band} GHz hop" if self._band else f"ch {self.single_channel}"

    def set_band(self, band: str | None) -> None:
        """Switch to a different band (or single-channel mode if band=None)."""
        self._apply_band(band)

    @property
    def is_paused(self) -> bool:
        return self._manual_paused

    def toggle_pause(self) -> None:
        with self._lock:
            self._manual_paused = not self._manual_paused
        self._changed_evt.set()

    def next_channel(self) -> None:
        self._changed_evt.set()

    def prev_channel(self) -> None:
        with self._lock:
            if self._channels:
                self._idx = (self._idx - 2) % len(self._channels)
        self._changed_evt.set()

    def adjust_interval(self, delta: float) -> None:
        self.interval = round(max(0.25, self.interval + delta), 2)

    def pause(self, seconds: float) -> None:
        """Pause hopping for `seconds` to capture time-sensitive packets (e.g. EAPOL)."""
        with self._lock:
            self._pause_until = time.monotonic() + seconds

    def stop(self) -> None:
        self._stop_evt.set()
        self._changed_evt.set()

    @property
    def current_channel(self) -> str:
        return str(self._current_ch) if self._current_ch else "?"

    def run(self) -> None:
        iface = None
        if _HAS_COREWLAN:
            try:
                client = CoreWLAN.CWWiFiClient.sharedWiFiClient()
                if client:
                    iface = client.interface()
                    if iface:
                        iface.disassociate()
            except Exception as e:
                print(f"[Warning] CoreWLAN init error: {e}", file=sys.stderr)

        while not self._stop_evt.is_set():
            with _pool():
                self._changed_evt.clear()
                
                with self._lock:
                    channels = list(self._channels)
                    band = self._band
                
                if band is None:
                    # Single-channel lock — park and wait for mode change
                    if channels:
                        self._current_ch = channels[0]
                        lock_channel_silent(channels[0], iface)
                    self.ready.set()
                    while (
                        not self._stop_evt.is_set() and not self._changed_evt.is_set()
                    ):
                        self._changed_evt.wait(timeout=1.0)
                    continue
                
                if not channels:
                    self._changed_evt.wait(timeout=1.0)
                    continue

                ch = channels[self._idx % len(channels)]
                self._current_ch = ch
                lock_channel_silent(ch, iface)
                self.ready.set()
                with self._lock:
                    self._idx = (self._idx + 1) % len(channels)

            start_sleep = time.monotonic()
            while True:
                with self._lock:
                    target_time = max(start_sleep + self.interval, self._pause_until)
                    is_paused = self._manual_paused
                now = time.monotonic()
                if not is_paused and now >= target_time:
                    break
                
                # Wait for the remaining time, but wake up on events
                timeout = None if is_paused else max(0, target_time - now)
                if self._changed_evt.wait(timeout=timeout):
                    break

