# Changelog

## 0.2.0

### Added
- `-V, --version`, and the version next to the name in the status bar, so you can tell which build is running.
- Status bar shows `Last frame N`, the radiotap channel of the last captured frame, next to the requested channel. It turns red when they differ while holding a channel.
- `LOCK FAILED` in the status bar when CoreWLAN rejects a channel change.
- `--channel-band` to pick the band for `-c` when a channel number exists in more than one band (6 GHz reuses 1, 5, 9, 13, 149, …).
- The held channel is re-applied every second, and once more when monitor mode comes up.

### Changed
- `CWChannel` objects are looked up once at startup and reused for every hop.
- A single-channel lock no longer turns into a full-band sweep.
- Channel numbers that exist in more than one band prefer the band the radio is already on, with a warning when 6 GHz was skipped.
- README: cross-band hopping explained with measurements, status bar documented, test hardware corrected to Wi-Fi 6.

### Fixed
- A nearby network whose SSID contained Rich markup such as `[/]` crashed the TUI. SSIDs and MACs are now shown as plain text.

### Removed
- `-I, --monitor` from the README CLI reference. The flag never existed; monitor mode is always on.
