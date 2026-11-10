# AirShark

![Python 3.10+](https://img.shields.io/badge/python-3.10+-blue) ![macOS](https://img.shields.io/badge/platform-macOS-lightgrey) ![License](https://img.shields.io/badge/license-MIT-green) ![pypi](https://img.shields.io/pypi/v/airshark)

Terminal Wi-Fi monitor for macOS. Puts the interface into monitor mode, hops channels, with support for WPA/WPA2 decryption.

<br>
<p align="center">
  <img src="assets/screenshot.png" alt="AirShark Dashboard" width="100%">
</p>
<br>

> [!NOTE]
> Currently in early development. Only been tested on an M1 MacBook Air (Wi-Fi 6, 2.4/5 GHz) running macOS 26.6. 6 GHz support is untested.

- **Capture:** `tshark -I` puts the interface into monitor mode, writes the pcap, and prints each frame as JSON (`-T ek`) for a background thread that feeds the TUI. With a named pipe as output, `dumpcap -I` captures instead and `tshark` reads from it.
- **Channel hopping:** Implemented using CoreWLAN via PyObjC. The interface is disassociated once at startup to allow raw packet capture.
- **UI:** [Textual](https://github.com/Textualize/textual).

## Requirements

- macOS
- Python 3.10+
- [Wireshark](https://www.wireshark.org/download.html) / tshark  
  During install, make sure to enable the **ChmodBPF** capture permissions. This allows AirShark to capture packets entirely **without `sudo`**.

## Installation

```bash
pip install airshark
```

Or clone from source and install in editable mode:

```bash
git clone https://github.com/Chiroyce1/airshark
cd airshark
pip install -e .
```

## Configuration

Credentials for decryption can come from the CLI or a .env file:

```env
WIFI_SSID="YourNetworkName"
WIFI_PASSWORD="YourPassphrase"
```

`SSID` and `PASSWORD` also work. CLI flags (`-s`/`-k`) override `.env`.

## Usage

```bash
# Monitor channel 6
airshark -i en0 -c 6

# Lock 6 GHz channel 5 (disambiguates it from 2.4 GHz channel 5)
airshark -i en0 -c 5 --channel-band 6

# Hop 2.4 GHz, 0.5 s per channel
airshark -i en0 --band 2.4 --dwell 0.5

# 5 GHz hop + live decryption
airshark -i en0 --band 5 -s HomeNet -k s3cr3t

```

Keybindings while running:

| Key       | Action                                 |
| --------- | -------------------------------------- |
| `h`       | Pause / resume channel hopping         |
| `,` / `.` | Previous / next channel in the band    |
| `=` / `-` | Dwell time up / down by 0.25 s         |
| `q`       | Quit                                   |

### Status bar

The status bar starts with the version (`AirShark v0.2.0`), so you can confirm which build is running; `airshark --version` prints it too. `CH 36 (5 GHz)` is the channel AirShark asked for. `Last frame 36` is the channel the last captured frame actually arrived on, read from its radiotap header. If they differ while holding a channel, `Last frame` turns red: the radio isn't where AirShark asked it to be. `LOCK FAILED` means CoreWLAN rejected the request outright. A request CoreWLAN accepts but doesn't carry out only shows up as a red `Last frame`.

### Troubleshooting

**If SSIDs show as `<Hidden>` on macOS:** Apple's privacy protections (TCC) classify Wi-Fi SSIDs as location data. If you install via `pip`, macOS may block the pip wrapper from reading SSIDs by redacting them.

1. Go to **System Settings > Privacy & Security > Location Services** and ensure your terminal (e.g., Ghostty, iTerm2, Terminal.app) is toggled **ON**.
2. If it still fails, run the module directly via Python so it inherits the correct permissions:
   ```bash
   python3 -m airshark
   ```

## Known Limitations

### EAPOL (4-Way Handshake) Capture

For reliable EAPOL capture (and subsequent WPA decryption), it is recommended to **lock AirShark to the target AP's specific channel** (e.g., `airshark -c 60`) rather than sweeping an entire band, or use the `h` keybind and select the channel using `,` and `.` keys.

### Multi-Band Hopping (2.4 + 5 GHz + 6 GHz)

Once the interface is in monitor mode, a cross-band channel change (2.4 GHz to 5 GHz or back) returns success and `wlanChannel()` reports the new channel, but the radio stays where it was. On an M1 MacBook Air (macOS 26.6), 23 of 23 cross-band hops did nothing, while every hop within a band worked. Adrian Granados [reported the same on M1 Macs in 2021](https://www.intuitibits.com/2021/02/05/whats-going-on-apple-part-2/). On the first Wi-Fi 7 Macs a March 2026 report said only the first hop worked at all ([Apple Developer Forums thread 818603](https://developer.apple.com/forums/thread/818603)); the reporter later wrote that a 26.3 beta let them change channels again.

So AirShark hops within one band at a time (`--band 2.4`, `5` or `6`), and sets that band before monitor mode starts. A band change made before monitor mode starts did take effect in testing.

### 6 GHz Channel Number Collisions

6 GHz channels are numbered 1, 5, 9, 13, …, so **1, 5, 9, 13, 149, 153, 157, 161, and 165** exist in more than one band. AirShark prefers the band the radio is currently using, but you can be explicit:

```bash
# 6 GHz channel 5, not 2.4 GHz channel 5
airshark --band single -c 5 --channel-band 6
```

`--channel-band` is only valid with `--band single`.

## Named pipe support

You can stream packets from AirShark to other tools like Wireshark using Unix named pipes.

1. **Create the named pipe:**
   ```bash
   mkfifo /tmp/airshark.pipe
   ```
2. **Start Wireshark reading from the pipe first:**

   ```bash
   wireshark -k -i /tmp/airshark.pipe &
   ```

3. **Run AirShark and output to the pipe:**
   ```bash
   airshark --band 5 -o /tmp/airshark.pipe
   ```

## CLI Reference

```
  -V, --version           Print the version and exit

capture:
  -i IFACE, --interface   Wireless interface (default: en0)
  -o FILE, --output       Output PCAP file or named pipe (default: airshark_capture.pcap)
  -c N, --channel         Channel for single mode (default: 6)
  --band BAND             Band to sweep: single | 2.4 | 5 | 6
  --channel-band BAND     Band for -c when --band single (disambiguates 5, 149, ...)
  --dwell SECS            Seconds per channel when hopping (default: 0.75)

decryption:
  -s, -S, --ssid SSID     Network SSID for WPA decryption
  -k PASSPHRASE, --key    WPA/WPA2 passphrase
```
