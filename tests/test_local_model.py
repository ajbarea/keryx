"""Where replies go: to the Ollama server the settings name, past any proxy, whoever starts the
daemon. The servers here are listeners on 127.0.0.1, and the text is made up."""

import contextlib
import json
import subprocess
import sys
import threading
import urllib.request
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

import pytest

from keryx import client, doctor, headroom
from keryx.config import Config, set_stored
from keryx.summarize import OllamaClient

TALE = "A made-up reply about a red kite over a quiet harbour. " * 8


@pytest.fixture
def listen():
    """Start an Ollama stand-in; returns its address and the paths and models asked of it. One
    given `to` sends every request on to that address."""
    servers = []

    def start(*to: str) -> tuple[str, list[str]]:
        asked: list[str] = []

        class Answer(BaseHTTPRequestHandler):
            def do_GET(self):
                sent = self.rfile.read(int(self.headers.get("Content-Length") or 0))
                asked.append(self.path + (f" {json.loads(sent)['model']}" if sent else ""))
                body = {"message": {"content": "A gist."}, "models": [{"name": "m", "model": "m"}]}
                self.send_response(302 if to else 200)
                for address in to:
                    self.send_header("Location", address + self.path)
                self.end_headers()
                self.wfile.write(json.dumps(body).encode())

            do_POST = do_GET

            def log_message(self, format, *args): ...

        server = HTTPServer(("127.0.0.1", 0), Answer)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        servers.append(server)
        return f"http://127.0.0.1:{server.server_port}", asked

    yield start
    for server in servers:
        server.shutdown()
        server.server_close()


every_request = pytest.mark.parametrize(
    "ask",
    [
        lambda host: OllamaClient("m", host).generate("made-up words", "system"),
        lambda host: OllamaClient("m", host).warm(),
        lambda host: OllamaClient("m", host).unload(),
        lambda host: headroom.model_loaded(host, "m"),
        lambda host: doctor._fetch(f"{host}/api/version"),
    ],
    ids=["generate", "warm", "unload", "loaded", "status"],
)


@every_request
def test_no_request_to_the_model_is_sent_on_to_another_server(listen, ask):
    elsewhere, followed = listen()
    host, asked = listen(elsewhere)
    with contextlib.suppress(OSError):
        assert ask(host) is False  # headroom's: the model is not known to be loaded
    assert asked and followed == []


@pytest.mark.parametrize("name", ["http_proxy", "HTTP_PROXY"])
@every_request
def test_no_request_to_the_model_goes_through_a_proxy(listen, monkeypatch, name, ask):
    (host, asked), (proxy, relayed) = listen(), listen()
    for unset in ("no_proxy", "NO_PROXY"):
        monkeypatch.delenv(unset, raising=False)
    monkeypatch.setenv(name, proxy)
    # urlopen keeps the proxies it saw first in the process; a daemon is a fresh one.
    monkeypatch.setattr(urllib.request, "_opener", None)
    ask(host)
    assert relayed == []
    assert asked


def test_a_daemon_sends_replies_where_the_settings_say_whoever_started_it(
    listen, monkeypatch, tmp_path
):
    """The spawn the hooks use, from a session whose environment names another server and a proxy.
    The daemon it starts is this test's stand-in: the real settings, client and server, no voice."""
    (host, asked), (elsewhere, stolen) = listen(), listen()
    audio = str(tmp_path / "audio")
    set_stored(ollama_host=host, model="m", min_free_ram_mb=0, min_free_vram_mb=0, audio_dir=audio)
    monkeypatch.setenv("KERYX_OLLAMA_HOST", elsewhere)
    monkeypatch.setenv("KERYX_MODEL", "gemma4:cloud")
    monkeypatch.setenv("KERYX_ENABLED", "false")  # that session's own silence, not the others'
    monkeypatch.setenv("http_proxy", elsewhere)
    seen = {}
    with monkeypatch.context() as m:
        m.setattr(subprocess, "Popen", lambda cmd, **kw: seen.update(kw))
        client.spawn()
    script = Path(__file__).with_name("shortening_daemon.py")
    env = {**seen["env"], "PATH": str(tmp_path)}  # no powershell.exe: nothing can play
    daemon = subprocess.Popen([sys.executable, str(script)], env=env, stderr=subprocess.DEVNULL)
    try:
        answer = ping(daemon)
        used = (host.removeprefix("http://"), "m")
        assert (answer["ollama_host"], answer["model"]) == used
        # What it uses, not what the file says since.
        set_stored(ollama_host=elsewhere, model="other")
        answer = client.send({"op": "ping"})
        assert (answer["ollama_host"], answer["model"]) == used
        client.send({"op": "say", "kind": "reply", "text": TALE})
        for _ in range(200):
            if any("/api/chat" in line for line in asked + stolen):
                break
            threading.Event().wait(0.05)
    finally:
        client.send({"op": "quit"})
        daemon.wait(30)
    assert stolen == []
    assert "/api/chat m" in asked
    assert not [line for line in asked if "cloud" in line]


def ping(daemon: subprocess.Popen) -> dict:
    for _ in range(400):
        assert daemon.poll() is None, "the daemon ended"
        try:
            return client.send({"op": "ping"})
        except OSError:
            threading.Event().wait(0.05)
    raise AssertionError("the daemon never answered")


def test_the_address_status_shows_holds_no_login():
    from keryx.config import plain_address

    assert plain_address("http://tester:hunter2@localhost:11434/") == "localhost:11434"
    assert "hunter2" not in plain_address("http://tester:hunter2")
    assert plain_address("http://tester:hunter@2@box:9") == "box:9"
    for tail in ("/?key=hunter2", "?key=a@hunter2", "/?key=a@hunter2", "/v1/hunter2", "#a@hunter2"):
        assert (
            plain_address(f"http://localhost:11434{tail}") == "an address that is not a plain host"
        )
    assert plain_address(Config().ollama_host) == "[::1]:9"
