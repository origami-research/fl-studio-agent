from __future__ import annotations

import json
import socket
import threading
import time
import wave
from contextlib import suppress

from fl_mcp.audio_stream import HEADER, MAGIC, AudioChunk, AudioEndpoint, main


def test_endpoint_preserves_pcm_metadata_and_publishes_port(tmp_path) -> None:
    endpoint = AudioEndpoint(tmp_path)
    endpoint.start()
    endpoint.publish(48_000)
    try:
        published = json.loads((tmp_path / "bridge_audio.json").read_text())
        assert published == {"host": "127.0.0.1", "port": endpoint.tcp_port, "proto": 1, "sample_rate": 48_000}
        pcm = b"\x01\x00\xfe\xff" * 1024
        packet = HEADER.pack(MAGIC, 7, 48000, 2, 1024, 3) + pcm
        received = b""
        hang_guard = time.monotonic() + 30
        with (
            socket.create_connection(("127.0.0.1", published["port"]), timeout=0.05) as listener,
            socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sender,
        ):
            # The endpoint may take a packet before it accepts the listener, so keep sending.
            while len(received) < len(packet) and time.monotonic() < hang_guard:
                sender.sendto(packet, ("127.0.0.1", endpoint.udp_port))
                with suppress(TimeoutError):
                    received += listener.recv(65536)
        assert AudioChunk.parse(received[: len(packet)]) == AudioChunk(7, 48000, 2, 1024, 3, pcm)
    finally:
        endpoint.close()
    assert not (tmp_path / "bridge_audio.json").exists()


def test_listen_cli_records_the_loopback_endpoint_offline(tmp_path) -> None:
    endpoint = AudioEndpoint(tmp_path)
    endpoint.start()
    endpoint.publish(48_000)
    output = tmp_path / "heard.wav"
    failure: list[BaseException] = []

    def listen() -> None:
        try:
            main(["--port-file", str(tmp_path / "bridge_audio.json"), "--seconds", "0.3", str(output)])
        except BaseException as exc:  # the thread returns the CLI failure to this test
            failure.append(exc)

    thread = threading.Thread(target=listen)
    thread.start()
    try:
        # Stream like the Bridge does, until the CLI's recording window closes.
        # A fixed sleep guessed when the listener had connected, and on a loaded
        # runner every packet could arrive before it did (#258).
        packet = HEADER.pack(MAGIC, 1, 48_000, 2, 1024, 0) + b"\x01\x00\xfe\xff" * 1024
        hang_guard = time.monotonic() + 30
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sender:
            while thread.is_alive() and time.monotonic() < hang_guard:
                sender.sendto(packet, ("127.0.0.1", endpoint.udp_port))
                thread.join(timeout=0.03)
    finally:
        endpoint.close()
    assert not thread.is_alive()
    assert not failure
    with wave.open(str(output), "rb") as recorded:
        assert recorded.getframerate() == 48_000
        assert recorded.getnframes() >= 1024
