from __future__ import annotations

import sys

if sys.platform != "darwin":
    print(
        "Error: AirShark is macOS only.\n"
        "Channel control uses CoreWLAN (PyObjC), which isn't available here.",
        file=sys.stderr,
    )
    sys.exit(1)

import argparse
import os

from dotenv import load_dotenv

from . import __version__

from .channel import (
    BAND_2G,
    BAND_5G,
    BAND_6G,
    ChannelHopper,
    get_active_interface,
    query_hardware_channels,
)
from .tui import AirSharkApp


def main() -> None:
    from .channel import _HAS_COREWLAN

    if not _HAS_COREWLAN:
        sys.exit(
            "Error: PyObjC CoreWLAN bindings not found.\n"
            "Install dependencies with: pip install pyobjc-framework-CoreWLAN"
        )
    
    load_dotenv()
    ssid_env = os.environ.get("WIFI_SSID") or os.environ.get("SSID")
    password_env = os.environ.get("WIFI_PASSWORD") or os.environ.get("PASSWORD")

    # Probe the adapter first so --band only lists what it actually supports.
    hw = query_hardware_channels()
    supported_bands = [b for b in (BAND_2G, BAND_5G, BAND_6G) if hw[b]]
    band_choices = ["single"] + supported_bands

    parser = argparse.ArgumentParser(
        prog="airshark",
        description=(
            "macOS terminal Wi-Fi monitor.\n"
            "Monitor mode, channel hop within one band, optional live WPA/WPA2 decryption."
        ),
        formatter_class=argparse.RawTextHelpFormatter,
        epilog=(
            "Note: macOS ignores cross-band hops in monitor mode, so hopping stays in one band.\n"
            f"This adapter: {', '.join(supported_bands) or 'unknown'}\n"
            "\n"
            "Examples:\n"
            "  airshark -c 6\n"
            "  airshark --band 2.4\n"
            "  airshark --band 5 --dwell 0.5\n"
            "  airshark --band 5 -s HomeNet -k 'passphrase'\n"
            "  airshark --band single -c 5 --channel-band 6\n"
        ),
    )
    parser.add_argument(
        "-V", "--version", action="version", version=f"%(prog)s {__version__}"
    )

    capture = parser.add_argument_group("capture")
    default_iface = get_active_interface()
    capture.add_argument(
        "-i",
        "--interface",
        default=default_iface,
        metavar="IFACE",
        help=f"Wireless interface (default: {default_iface})",
    )
    capture.add_argument(
        "-o",
        "--output",
        default="airshark_capture.pcap",
        metavar="FILE",
        help="PCAP path or named pipe (default: airshark_capture.pcap)",
    )
    capture.add_argument(
        "-c",
        "--channel",
        type=int,
        default=6,
        metavar="N",
        help=(
            "Channel when --band single (default: 6).\n"
            "Use --channel-band if the number exists in multiple bands."
        ),
    )
    capture.add_argument(
        "--band",
        default="single",
        choices=band_choices,
        metavar="BAND",
        help=(
            "Band to sweep: single | 2.4 | 5 | 6\n"
            "Multiple bands in one sweep are not supported by macOS."
        ),
    )
    capture.add_argument(
        "--channel-band",
        choices=supported_bands,
        metavar="BAND",
        help=(
            "Band for -c when --band single. Needed only when the channel\n"
            "number exists in multiple bands (6 GHz reuses 1, 5, 9, 13, 149, ...)."
        ),
    )
    capture.add_argument(
        "--dwell",
        type=float,
        default=0.75,
        metavar="SECS",
        help="Seconds per channel while hopping (default: 0.75)",
    )

    decrypt = parser.add_argument_group("decryption")
    decrypt.add_argument(
        "-s",
        "-S",
        "--ssid",
        metavar="SSID",
        help="SSID for WPA decryption (overrides .env)",
    )
    decrypt.add_argument(
        "-k",
        "--key",
        metavar="PASSPHRASE",
        help="WPA/WPA2 passphrase (overrides .env)",
    )

    args = parser.parse_args()

    if args.channel_band and args.band != "single":
        parser.error("--channel-band is only valid with --band single.")
    if args.channel_band and args.channel not in hw.get(args.channel_band, []):
        parser.error(
            f"Channel {args.channel} is not available in the "
            f"{args.channel_band} GHz band on this adapter."
        )

    ssid = args.ssid or ssid_env
    password = args.key or password_env
    band = None if args.band == "single" else args.band

    hopper = ChannelHopper(
        band=band,
        single_channel=args.channel,
        interval=args.dwell,
        single_band=args.channel_band,
    )
    hopper.start()
    hopper.ready.wait(timeout=3.0)

    sys.stdout.write("\x1b]2;AirShark\x07")
    sys.stdout.flush()

    try:
        AirSharkApp(
            hopper=hopper,
            write_path=args.output,
            ssid=ssid,
            password=password,
            interface=args.interface,
            monitor=True,
        ).run()
    finally:
        hopper.stop()
        hopper.join(timeout=2.0)


if __name__ == "__main__":
    main()