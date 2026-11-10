from __future__ import annotations

from rich.text import Text
from textual.app import App, ComposeResult
from textual.binding import Binding
from textual.containers import Horizontal, Vertical
from textual.widgets import DataTable, Footer, Label, Static

import airshark
from airshark.channel import ChannelHopper

from .models import SessionState


class StatusBar(Static):
    """Single-line status strip rendered at the top of the screen."""

    def update_status(
        self,
        hopper: ChannelHopper,
        total_pkts: int,
        decrypted_pkts: int,
        ssid: str,
        ap_count: int,
        client_count: int,
        target_4whs_captured: bool = False,
        last_channel: int | None = None,
    ) -> None:
        dec = ""
        if ssid:
            if target_4whs_captured or decrypted_pkts > 0:
                dec = f"  │  Decryption: [bold green]Active[/] [white]\\[{decrypted_pkts} pkts][/]"
            else:
                dec = f"  │  Decryption: [yellow]Waiting (EAPOL)[/]"
        mode_str = "[red]PAUSED[/]" if hopper.is_paused else f"[yellow]{hopper.mode}[/]"

        # Requested channel vs. the radiotap channel of the last frame. A
        # failed cross-band hop still returns success, so only this shows it.
        listening = hopper.current_channel
        band = hopper.channel_band
        band_str = f" [dim]({band} GHz)[/]" if band else ""
        ch_color = "cyan" if hopper.channel_locked else "bold red"
        lock_str = "" if hopper.channel_locked else " [bold red]LOCK FAILED[/]"
        if last_channel is None:
            frame_str = "[dim]?[/]"
        elif str(last_channel) != listening:
            # Red when holding a channel; yellow while hopping (a frame from
            # just before the hop is normal).
            color = "red" if (hopper.is_paused or hopper.band is None) else "yellow"
            frame_str = f"[bold {color}]{last_channel}[/]"
        else:
            frame_str = f"[cyan]{last_channel}[/]"

        self.update(
            f"[bold green]▸ AirShark[/] [dim]v{airshark.__version__}[/]  "
            f"CH [{ch_color}]{listening}[/]{band_str}{lock_str}  │  "
            f"Last frame [white]{frame_str}[/]  │  "
            f"Mode {mode_str}  │  "
            f"Dwell [yellow]{hopper.interval:.2f}s[/]  │  "
            f"Pkts [white]{total_pkts}[/]{dec}  │  "
            f"APs [yellow]{ap_count}[/]  │  "
            f"Clients [blue]{client_count}[/]"
        )


class AirSharkApp(App):
    """Live Wi-Fi monitoring dashboard built with Textual."""

    CSS = """
    Screen {
        layout: vertical;
        background: transparent;
    }
    StatusBar {
        height: 1;
        background: transparent;
        color: $text;
        padding: 0 1;
    }
    #tables {
        height: 1fr;
        layout: horizontal;
        background: transparent;
    }
    #ap-panel {
        width: 3fr;
        border: tall $primary;
        padding: 0;
        box-sizing: border-box;
        background: transparent;
    }
    #client-panel {
        width: 2fr;
        border: tall $success;
        padding: 0;
        box-sizing: border-box;
        background: transparent;
    }
    DataTable {
        height: 1fr;
        background: transparent;
    }
    """

    BINDINGS = [  # type: ignore[assignment]  # noqa: RUF012
        Binding("h", "toggle_hop", "Hop", show=True),
        Binding("comma", "prev_channel", "Prev CH", show=True, key_display=","),
        Binding("full_stop", "next_channel", "Next CH", show=True, key_display="."),
        Binding("=", "interval_up", "+Dwell", show=True),
        Binding("-", "interval_down", "-Dwell", show=True),
        Binding("q", "quit", "Quit", show=True),
        Binding("ctrl+c", "quit", "Quit", show=False),
    ]

    def __init__(
        self,
        hopper: ChannelHopper,
        write_path: str,
        ssid: str | None = None,
        password: str | None = None,
        interface: str = "en0",
        monitor: bool = True,
    ):
        super().__init__()
        self.hopper = hopper
        self.write_path = write_path
        self.ssid = ssid
        self.password = password
        self.interface = interface
        self.monitor = monitor
        self.state = SessionState()
        self.session: airshark.CaptureSession | None = None

    def compose(self) -> ComposeResult:
        yield StatusBar(id="status")
        with Horizontal(id="tables"):
            with Vertical(id="ap-panel"):
                yield Label(" Access Points")
                yield DataTable(id="ap-table", zebra_stripes=True)
            with Vertical(id="client-panel"):
                yield Label(" Clients")
                yield DataTable(id="client-table", zebra_stripes=True)
        yield Footer()

    def on_mount(self) -> None:
        self.title = "AirShark"
        ap_table = self.query_one("#ap-table", DataTable)
        ap_table.cursor_type = "none"
        for col, key in [("BSSID", "bssid"), ("SSID", "ssid"), ("CH", "ch"), ("RSSI", "rssi"), ("Pkts", "pkts")]:
            ap_table.add_column(col, key=key)

        cl_table = self.query_one("#client-table", DataTable)
        cl_table.cursor_type = "none"
        for col, key in [("Client MAC", "mac"), ("Associated AP", "ap"), ("CH", "ch"), ("HS", "hs"), ("Pkts", "pkts")]:
            cl_table.add_column(col, key=key)

        self.session = airshark.CaptureSession(
            interface=self.interface,
            monitor_mode=self.monitor,
            output_file=self.write_path,
            callback=self.handle_packet,
            ssid=self.ssid,
            password=self.password,
            app_notify=self.notify,
            on_monitor_ready=self.hopper.relock,
        )
        self.session.start()
        self.set_interval(0.5, self._refresh_tables)

    def handle_packet(self, pkt: airshark.Packet) -> None:
        if pkt.is_eapol:
            # freeze channel for 5s to ensure we capture the full 4-way handshake
            self.hopper.pause(5.0)
        
        # Process directly in the background thread (State is thread-safe!). 
        # This completely bypasses the UI queue, allowing thousands of packets/sec!
        self.state.process_packet(pkt)

    def _refresh_tables(self) -> None:
        aps = self.state.get_access_points_snapshot()
        clients = self.state.get_clients_snapshot()
        
        self._render_ap_table(aps)
        self._render_client_table(aps, clients)
        
        target_4whs_captured = False
        if self.ssid:
            target_bssids = {b for b, d in aps.items() if d["SSID"] == self.ssid}
            for c in clients.values():
                if c["AP BSSID"] in target_bssids and {1, 2, 3, 4}.issubset(c.get("eapol_msgs", set())):
                    target_4whs_captured = True
                    break
        
        self.query_one(StatusBar).update_status(
            self.hopper,
            self.state.total_packets,
            self.state.decrypted_packets,
            self.ssid or "",
            len(aps),
            len(clients),
            target_4whs_captured,
            self.state.get_last_channel(),
        )

    def _rssi_markup(self, rssi: int | None) -> str:
        if rssi is None:
            return "N/A"
        if rssi >= -60:
            return f"[bold green]{rssi} dBm[/]"
        if rssi >= -75:
            return f"[yellow]{rssi} dBm[/]"
        return f"[red]{rssi} dBm[/]"

    def _render_ap_table(self, aps: dict) -> None:
        from textual.widgets.data_table import DuplicateKey
        table = self.query_one("#ap-table", DataTable)
        for bssid, data in aps.items():
            # SSIDs and MACs come off the air: render them as plain Text, never
            # as markup (an SSID containing "[/]" would crash the table).
            ssid = data["SSID"] or ""
            if self.ssid and ssid == self.ssid:
                ssid_display = Text.assemble((ssid, "bold green"), " ", ("[dec]", "dim"))
            elif ssid:
                ssid_display = Text(ssid)
            else:
                ssid_display = Text("<Hidden>", style="dim")
                
            ch_display = str(data["Channel"]) if data["Channel"] is not None else "?"
            rssi_display = self._rssi_markup(data["RSSI"])
            pkts_display = str(data["Packets"])

            try:
                table.add_row(
                    Text(bssid), ssid_display, ch_display, rssi_display, pkts_display,
                    key=bssid,
                )
            except DuplicateKey:
                table.update_cell(bssid, "ssid", ssid_display)
                table.update_cell(bssid, "ch", ch_display)
                table.update_cell(bssid, "rssi", rssi_display)
                table.update_cell(bssid, "pkts", pkts_display)
                
        table.sort("rssi", key=lambda val: int(str(val).split(" dBm")[0].split("]")[-1]) if "dBm" in str(val) else -200, reverse=True)

    def _render_client_table(self, aps: dict, clients: dict) -> None:
        from textual.widgets.data_table import DuplicateKey
        table = self.query_one("#client-table", DataTable)
        for mac, data in clients.items():
            ap_bssid = data["AP BSSID"]
            ap_ssid = aps.get(ap_bssid, {}).get("SSID")
            ap_label = Text(ap_ssid, style="green") if ap_ssid else Text(ap_bssid or "?")

            eapol = data.get("eapol_msgs", set())
            if not eapol:
                hs = ""
            elif {1, 2, 3, 4}.issubset(eapol):
                hs = "[bold red]4WHS[/]"
            else:
                hs = ",".join(str(m) for m in sorted(eapol))

            ch_display = str(data["Channel"]) if data["Channel"] is not None else "?"
            pkts_display = str(data["Packets"])

            try:
                table.add_row(
                    Text(mac), ap_label, ch_display, hs, pkts_display,
                    key=mac,
                )
            except DuplicateKey:
                table.update_cell(mac, "ap", ap_label)
                table.update_cell(mac, "ch", ch_display)
                table.update_cell(mac, "hs", hs)
                table.update_cell(mac, "pkts", pkts_display)
                
        table.sort("pkts", key=lambda val: int(str(val)) if str(val).isdigit() else 0, reverse=True)

    def action_toggle_hop(self) -> None:
        self.hopper.toggle_pause()

    def action_next_channel(self) -> None:
        self.hopper.next_channel()

    def action_prev_channel(self) -> None:
        self.hopper.prev_channel()

    def action_interval_up(self) -> None:
        self.hopper.adjust_interval(+0.25)

    def action_interval_down(self) -> None:
        self.hopper.adjust_interval(-0.25)

    def on_unmount(self) -> None:
        self.hopper.stop()
        if self.session:
            self.session.stop()
            
        # Restore normal Wi-Fi connection when app closes
        from airshark.channel import reconnect_wifi
        reconnect_wifi(self.interface)

    async def action_quit(self) -> None:
        import asyncio
        self.hopper.stop()
        if self.session:
            await asyncio.to_thread(self.session.stop)
        self.exit()
