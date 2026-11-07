"""Wi-Fi channel control and single-band channel hopping for macOS.

Once the interface is in monitor mode, ``setWLANChannel_error_`` across bands
(2.4 <-> 5 GHz) returns success and ``wlanChannel()`` reports the new channel,
but the radio stays where it was. Hops within a band work. (Measured on an M1
MacBook Air, macOS 26.6.) So AirShark hops within one band, chosen with
``--band``, and sets that band before monitor mode starts.
"""

from __future__ import annotations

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
    """Autorelease pool (background threads have no run loop to drain one)."""
    return objc.autorelease_pool() if objc is not None else nullcontext()


# CoreWLAN band enum values used by CWChannel.channelBand()
_BAND_ENUMS: dict[str, int] = {BAND_2G: 1, BAND_5G: 2, BAND_6G: 3}
_BAND_FROM_ENUM: dict[int, str] = {v: k for k, v in _BAND_ENUMS.items()}


def _fallback_channels() -> dict[str, list[int]]:
    return {BAND_2G: list(_FALLBACK_2G), BAND_5G: list(_FALLBACK_5G), BAND_6G: []}


def _build_catalog(
    supported,
) -> tuple[dict[str, list[int]], dict[tuple[str, int], object]]:
    """Group channels by band and map ``(band, number)`` to the narrowest ``CWChannel``."""
    bands: dict[str, list[int]] = {BAND_2G: [], BAND_5G: [], BAND_6G: []}
    channel_map: dict[tuple[str, int], object] = {}

    for ch in supported:
        num = ch.channelNumber()
        band = _BAND_FROM_ENUM.get(int(ch.channelBand()))
        if band is None:
            continue

        key = (band, num)
        current = channel_map.get(key)
        if current is None or ch.channelWidth() < current.channelWidth():
            channel_map[key] = ch
        bands[band].append(num)

    for band in bands:
        bands[band] = sorted(set(bands[band]))

    return bands, channel_map


def query_hardware_catalog(
) -> tuple[dict[str, list[int]], dict[tuple[str, int], object]]:
    """Query CoreWLAN once for channels by band and the ``CWChannel`` map.

    Falls back to static lists (and an empty map) if CoreWLAN is unavailable.
    """
    if not _HAS_COREWLAN:
        return _fallback_channels(), {}
    try:
        with _pool():
            client = CoreWLAN.CWWiFiClient.sharedWiFiClient()
            iface = client.interface() if client else None
            supported = iface.supportedWLANChannels() if iface else None
            if not supported:
                raise RuntimeError("supportedWLANChannels() returned nothing")
            return _build_catalog(supported)
    except Exception as e:  # noqa: BLE001 — ObjC runtime exceptions are not typed
        print(
            f"[Warning] Could not query hardware channels from CoreWLAN: {e}. "
            "Falling back to static channel lists.",
            file=sys.stderr,
        )
        return _fallback_channels(), {}


def query_hardware_channels() -> dict[str, list[int]]:
    """Return the adapter's supported channels, grouped by band.

    Returns:
        dict with keys ``"2.4"``, ``"5"``, ``"6"`` → sorted channel number lists.
    """
    return query_hardware_catalog()[0]


def get_current_band(iface=None) -> str | None:
    """Return the band the Wi-Fi radio is currently tuned to, if known."""
    if not _HAS_COREWLAN:
        return None
    try:
        with _pool():
            if iface is None:
                client = CoreWLAN.CWWiFiClient.sharedWiFiClient()
                iface = client.interface() if client else None
            channel = iface.wlanChannel() if iface else None
            if channel:
                return _BAND_FROM_ENUM.get(int(channel.channelBand()))
    except Exception:  # noqa: BLE001 — ObjC runtime exceptions are not typed
        pass
    return None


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


# (band, channel) pairs whose lock already failed, so each is logged once.
_failed_locks: set[tuple[str | None, int]] = set()
_failed_locks_lock = threading.Lock()


def set_channel(
    channel: int,
    iface=None,
    band: str | None = None,
    *,
    target=None,
    channel_map: dict[tuple[str, int], object] | None = None,
) -> tuple[bool, str]:
    """Set ``channel`` via CoreWLAN. Returns ``(success, message)``.

    ``band`` disambiguates numbers that exist in more than one band (6 GHz
    reuses 1, 5, 9, 13, 149, ...). Pass ``target`` or ``channel_map`` to skip
    the ``supportedWLANChannels()`` lookup.

    Success means CoreWLAN accepted the request, not that the radio moved:
    see the module docstring.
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

        target_ch = target
        if target_ch is None and channel_map is not None:
            if band is not None:
                if band not in _BAND_ENUMS:
                    return False, f"Unknown band {band!r}."
                target_ch = channel_map.get((band, channel))
                if target_ch is None:
                    return (
                        False,
                        f"Channel {channel} is not supported in the {band} GHz band.",
                    )
            else:
                for candidate in (BAND_2G, BAND_5G, BAND_6G):
                    target_ch = channel_map.get((candidate, channel))
                    if target_ch is not None:
                        break
                if target_ch is None:
                    return (
                        False,
                        f"Channel {channel} is not supported by this hardware.",
                    )

        if target_ch is None:
            supported = iface.supportedWLANChannels()
            if not supported:
                return False, "Could not query supported channels."

            matches = [ch for ch in supported if ch.channelNumber() == channel]
            if band is not None:
                band_enum = _BAND_ENUMS.get(band)
                if band_enum is None:
                    return False, f"Unknown band {band!r}."
                matches = [
                    ch for ch in matches if int(ch.channelBand()) == band_enum
                ]
                if not matches:
                    return (
                        False,
                        f"Channel {channel} is not supported in the {band} GHz band.",
                    )
            if not matches:
                return False, f"Channel {channel} is not supported by this hardware."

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


def lock_channel_silent(
    channel: int,
    iface=None,
    band: str | None = None,
    *,
    target=None,
    channel_map: dict[tuple[str, int], object] | None = None,
) -> bool:
    """Set the channel; log only the first failure per (band, channel)."""
    success, msg = set_channel(
        channel,
        iface,
        band=band,
        target=target,
        channel_map=channel_map,
    )
    key = (band, channel)
    if success:
        with _failed_locks_lock:
            _failed_locks.discard(key)
    else:
        with _failed_locks_lock:
            first_failure = key not in _failed_locks
            _failed_locks.add(key)
        if first_failure:
            print(f"[Warning] {msg}", file=sys.stderr)
    return success


def lock_channel_verbose(
    channel: int,
    iface=None,
    band: str | None = None,
    *,
    target=None,
    channel_map: dict[tuple[str, int], object] | None = None,
) -> None:
    success, msg = set_channel(
        channel,
        iface,
        band=band,
        target=target,
        channel_map=channel_map,
    )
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
    """Background thread that sweeps the adapter's channels within one band.

    Args:
        band:           Band to sweep (``"2.4"``, ``"5"``, ``"6"``), or ``None``
                        to hold ``single_channel``.
        single_channel: Channel to hold when ``band`` is ``None``.
        interval:       Dwell time per channel in seconds.
        single_band:    Band for ``single_channel`` when the number exists in
                        more than one band.
    """

    # Re-apply the held channel this often.
    RELOCK_INTERVAL = 1.0

    def __init__(
        self,
        band: str | None,
        single_channel: int = 6,
        interval: float = 2.0,
        single_band: str | None = None,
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
        self._single_channel_band: str | None = None
        self._channel_locked = True

        # Query once; hops and relocks reuse the cached CWChannel objects.
        self._hw, self._channel_map = query_hardware_catalog()
        self.available_bands: list[str] = [
            b for b in (BAND_2G, BAND_5G, BAND_6G) if self._hw[b]
        ]

        if single_band is not None and not self._hw.get(single_band):
            print(
                f"[Warning] Band {single_band!r} has no channels on this adapter. "
                f"Available: {self.available_bands}. Ignoring --channel-band.",
                file=sys.stderr,
            )
            single_band = None

        self._single_band_override = single_band
        self._current_band_hint = get_current_band() if band is None else None
        self._pause_until = 0.0
        self._manual_paused = band is None

        # band=None is a single-channel lock; don't infer a sweep band from it.
        self._apply_band(band, start_channel=single_channel)

    def _has_channel(self, band: str, channel: int) -> bool:
        if self._channel_map:
            return (band, channel) in self._channel_map
        return channel in self._hw.get(band, [])

    def _candidate_bands(self, channel: int) -> list[str]:
        return [
            b for b in (BAND_2G, BAND_5G, BAND_6G) if self._has_channel(b, channel)
        ]

    def _resolve_single_band(self, channel: int, *, warn: bool = True) -> str | None:
        """Band for a single-channel lock: ``--channel-band``, else the radio's
        current band, else 2.4 -> 5 -> 6 (with a warning if 6 GHz was skipped)."""
        if self._single_band_override is not None:
            return self._single_band_override

        candidates = self._candidate_bands(channel)
        if not candidates:
            return None
        if self._current_band_hint in candidates:
            resolved = self._current_band_hint
        else:
            resolved = candidates[0]

        if warn and len(candidates) > 1 and resolved != BAND_6G and BAND_6G in candidates:
            print(
                f"[Warning] Channel {channel} exists in "
                f"{', '.join(candidates)} GHz; using {resolved} GHz. "
                f"Pass --channel-band 6 to lock 6 GHz.",
                file=sys.stderr,
            )
        return resolved

    def _refresh_single_band_hint(self, iface=None) -> None:
        """Re-read the radio's current band just before capture starts."""
        if self._band is not None or self._single_band_override is not None:
            return
        hint = get_current_band(iface)
        with self._lock:
            if self._band is not None or not self._channels:
                return
            self._current_band_hint = hint
            self._single_channel_band = self._resolve_single_band(
                self._channels[0], warn=False
            )

    def _apply_band(self, band: str | None, start_channel: int | None = None) -> None:
        """Set the channel list from hardware data for the requested band."""
        default_channel = start_channel if start_channel is not None else self.single_channel
        new_channels = []
        single_band = None

        if band is None:
            new_channels = [default_channel]
            single_band = self._resolve_single_band(default_channel)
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
                new_channels = [default_channel]
                band = None
                single_band = self._resolve_single_band(default_channel)
                
        with self._lock:
            self._band = band
            self._single_channel_band = single_band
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
    def channel_band(self) -> str | None:
        """Band of the current channel, including single-channel mode."""
        with self._lock:
            if self._band is not None:
                return self._band
            return self._single_channel_band

    @property
    def mode(self) -> str:
        """Human-readable mode string for display."""
        with self._lock:
            band = self._band
            single_band = self._single_channel_band
        if band is not None:
            return f"{band} GHz hop"
        return f"locked ({single_band} GHz)" if single_band else "locked"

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
        with self._lock:
            if self._channels:
                self._idx = (self._idx + 1) % len(self._channels)
        self._changed_evt.set()

    def prev_channel(self) -> None:
        with self._lock:
            if self._channels:
                self._idx = (self._idx - 1) % len(self._channels)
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

    def relock(self) -> None:
        """Re-apply the current channel now (called when monitor mode is up)."""
        self._changed_evt.set()

    @property
    def current_channel(self) -> str:
        return str(self._current_ch) if self._current_ch else "?"

    @property
    def channel_locked(self) -> bool:
        """Whether the most recent channel apply reported success."""
        with self._lock:
            return self._channel_locked

    def _lock_channel(self, channel: int, iface, band: str | None) -> None:
        """Apply a channel using the cached ``CWChannel`` when available."""
        target = (
            self._channel_map.get((band, channel)) if band is not None else None
        )
        ok = lock_channel_silent(
            channel,
            iface,
            band=band,
            target=target,
            channel_map=self._channel_map or None,
        )
        with self._lock:
            self._channel_locked = ok

    def run(self) -> None:
        iface = None
        if _HAS_COREWLAN:
            try:
                client = CoreWLAN.CWWiFiClient.sharedWiFiClient()
                if client:
                    iface = client.interface()
                    if iface:
                        self._refresh_single_band_hint(iface)
                        iface.disassociate()
            except Exception as e:
                print(f"[Warning] CoreWLAN init error: {e}", file=sys.stderr)

        while not self._stop_evt.is_set():
            with _pool():
                self._changed_evt.clear()
                
                with self._lock:
                    channels = list(self._channels)
                    band = self._band
                    single_band = self._single_channel_band
                    idx = self._idx
                
                if band is None:
                    # Single-channel lock: apply, then re-apply every RELOCK_INTERVAL.
                    if channels:
                        self._current_ch = channels[0]
                        self._lock_channel(channels[0], iface, single_band)
                    self.ready.set()
                    while (
                        not self._stop_evt.is_set() and not self._changed_evt.is_set()
                    ):
                        self._changed_evt.wait(timeout=self.RELOCK_INTERVAL)
                        if self._stop_evt.is_set() or self._changed_evt.is_set():
                            break

                        with self._lock:
                            channels = list(self._channels)
                            band = self._band
                            single_band = self._single_channel_band
                        if band is not None:
                            # Mode changed while parked; let the outer loop hop.
                            break
                        if channels:
                            self._current_ch = channels[0]
                            self._lock_channel(channels[0], iface, single_band)
                    continue
                
                if not channels:
                    self._changed_evt.wait(timeout=1.0)
                    continue

                ch = channels[idx % len(channels)]
                self._current_ch = ch
                self._lock_channel(ch, iface, band)
                self.ready.set()

            start_sleep = time.monotonic()
            next_relock = start_sleep + self.RELOCK_INTERVAL
            auto_advance = False
            while True:
                with self._lock:
                    target_time = max(start_sleep + self.interval, self._pause_until)
                    is_paused = self._manual_paused
                now = time.monotonic()
                if not is_paused and now >= target_time:
                    auto_advance = True
                    break

                # Re-apply while holding (pause, EAPOL hold, long dwell).
                if now >= next_relock:
                    self._lock_channel(ch, iface, band)
                    next_relock = now + self.RELOCK_INTERVAL
                    now = time.monotonic()

                # Wait for the remaining time, but wake up on events
                timeout = None if is_paused else max(0, target_time - now)
                if next_relock > now:
                    timeout = (
                        next_relock - now
                        if timeout is None
                        else min(timeout, next_relock - now)
                    )
                if self._changed_evt.wait(timeout=timeout):
                    break

            if auto_advance:
                with self._lock:
                    # next/prev/mode changes already positioned _idx while we
                    # were waking; only an uninterrupted dwell advances it.
                    if not self._changed_evt.is_set() and self._channels:
                        self._idx = (self._idx + 1) % len(self._channels)

