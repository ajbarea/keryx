import hashlib
import json
import sys
import threading
import time
import urllib.error
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import ClassVar

import pytest

from keryx.summarize import (
    DIRECT_MAX_CHARS,
    EXAMPLES,
    GENERATE_TIMEOUT,
    HEADROOM_TOKENS,
    INPUT_TOKEN_BUDGET,
    LOAD_TIMEOUT,
    MAX_INPUT_CHARS,
    NUM_CTX,
    NUM_PREDICT,
    OVERHEAD_TOKENS,
    ROOM_TOKENS,
    SPOKEN_MAX_CHARS,
    SYSTEM_PROMPT,
    UNLOAD_TIMEOUT,
    ContextOverflow,
    OllamaClient,
    _framed,
    model_input,
    ollama_keep_alive,
    spoken,
    spoken_line,
)


class FakeClient:
    def __init__(self, reply="I fixed it. Please review the PR.", exc=None, prompt_tokens=None):
        self.reply = reply
        self.exc = exc
        self.prompt_tokens = (
            list(prompt_tokens) if isinstance(prompt_tokens, list) else prompt_tokens
        )
        self.prompts: list[str] = []
        self.last_prompt_tokens: int | None = None

    def generate(self, prompt, system):
        self.prompts.append(prompt)
        if self.exc:
            raise self.exc
        if isinstance(self.prompt_tokens, list):
            self.last_prompt_tokens = self.prompt_tokens.pop(0) if self.prompt_tokens else None
        elif callable(self.prompt_tokens):
            self.last_prompt_tokens = self.prompt_tokens(prompt)
        if isinstance(self.reply, list):
            return self.reply.pop(0)
        return self.reply


LONG = "I changed the parser. " * 20


def test_short_reply_is_spoken_directly_without_the_model():
    client = FakeClient()
    assert spoken_line("**Done.** Tests pass.", client) == "Done. Tests pass."
    assert client.prompts == []


def test_long_reply_goes_through_the_model_with_cleaned_text():
    client = FakeClient()
    assert spoken_line(LONG + "\n```\ncode()\n```", client) == "I fixed it. Please review the PR."
    assert "code()" not in client.prompts[0]
    assert len(LONG) > DIRECT_MAX_CHARS


def test_model_output_is_cleaned_and_unquoted():
    client = FakeClient(reply='"**I fixed** `src/a/b.py`."')
    assert spoken_line(LONG, client) == "I fixed b.py."


def test_model_down_falls_back_to_opening_sentences():
    client = FakeClient(exc=urllib.error.URLError("refused"))
    out = spoken_line(LONG, client)
    assert out.startswith("I changed the parser.")
    assert len(out) <= SPOKEN_MAX_CHARS


def test_empty_model_output_falls_back():
    assert spoken_line(LONG, FakeClient(reply="   ")).startswith("I changed the parser.")


def test_no_client_falls_back():
    assert spoken_line(LONG, None).startswith("I changed the parser.")


def test_code_only_reply_is_silent():
    assert spoken_line("```\nx = 1\n```", FakeClient()) == ""


class SlowOllama(BaseHTTPRequestHandler):
    """Loads slower than the chat timeout, then chats instantly."""

    load_seconds: ClassVar[float] = 2.0
    chat_seconds: ClassVar[float] = 0.0
    requests: ClassVar[list[str]] = []
    bodies: ClassVar[list[dict]] = []
    prompt_eval_counts: ClassVar[list[int]] = []
    replies: ClassVar[list[str]] = []
    # (status, body) answers for /api/chat, used before `replies`: Ollama's real error replies.
    errors: ClassVar[list[tuple[int, str]]] = []

    def do_POST(self):
        self.bodies.append(json.loads(self.rfile.read(int(self.headers["Content-Length"]))))
        self.requests.append(self.path)
        if self.path == "/api/generate":
            time.sleep(self.load_seconds)
            body = {"done": True}
        elif self.errors:
            status, text = self.errors.pop(0)
            data = text.encode()
            self.send_response(status)
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)
            return
        else:
            time.sleep(self.chat_seconds)
            reply = self.replies.pop(0) if self.replies else "I fixed the parser."
            body: dict = {"message": {"content": reply}}
            if self.prompt_eval_counts:
                body["prompt_eval_count"] = self.prompt_eval_counts.pop(0)
        data = json.dumps(body).encode()
        self.send_response(200)
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def log_message(self, format, *args):
        pass


class QuietServer(ThreadingHTTPServer):
    def handle_error(self, request, client_address):
        # A client that timed out leaves the handler a broken pipe; anything else is a bug.
        if not isinstance(sys.exc_info()[1], BrokenPipeError | ConnectionResetError):
            super().handle_error(request, client_address)


@pytest.fixture
def slow_ollama():
    SlowOllama.requests = []
    SlowOllama.bodies = []
    SlowOllama.prompt_eval_counts = []
    SlowOllama.replies = []
    SlowOllama.errors = []
    SlowOllama.chat_seconds = 0.0
    SlowOllama.load_seconds = 2.0
    server = QuietServer(("127.0.0.1", 0), SlowOllama)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    yield f"http://127.0.0.1:{server.server_address[1]}"
    server.shutdown()
    server.server_close()


def test_a_cold_load_longer_than_the_chat_timeout_still_gets_the_gist(slow_ollama):
    client = OllamaClient("m", slow_ollama, timeout=1.0)
    assert SlowOllama.load_seconds > client.timeout
    assert spoken_line(LONG, client) == "I fixed the parser."
    assert SlowOllama.requests == ["/api/generate", "/api/chat"]


def test_generation_is_still_bounded_by_the_short_timeout(slow_ollama):
    SlowOllama.load_seconds = 0.0
    SlowOllama.chat_seconds = 3.0
    client = OllamaClient("m", slow_ollama, timeout=1.0, load_timeout=5.0)
    assert spoken_line(LONG, client).startswith("I changed the parser.")


def test_load_timeout_outlasts_the_slowest_cold_load_measured():
    assert LOAD_TIMEOUT > 44


def test_design_doc_states_the_timeouts_in_use():
    design = " ".join(
        (Path(__file__).resolve().parents[1] / "docs" / "design.md").read_text().split()
    )
    assert f"under a {LOAD_TIMEOUT:g} s timeout" in design
    assert f"generates under {GENERATE_TIMEOUT:g} s" in design
    assert f"a {NUM_CTX}-token context" in design
    assert f"up to {MAX_INPUT_CHARS} characters" in design


# The prompt OVERHEAD_TOKENS was measured on: any edit to SYSTEM_PROMPT or EXAMPLES fails
# here until OVERHEAD_TOKENS is re-measured and this updated with it.
OVERHEAD_MEASURED_ON_SHA256 = "fbac5cb69292156a"
REAL_TOKENS_PER_CHAR = 0.32
ID_DENSE_TOKENS_PER_CHAR = 0.87


def test_the_overhead_was_measured_on_this_prompt():
    text = SYSTEM_PROMPT + "".join(_framed(m) + s for m, s in EXAMPLES)
    digest = hashlib.sha256(text.encode()).hexdigest()[:16]
    assert digest == OVERHEAD_MEASURED_ON_SHA256, "prompt changed: re-measure OVERHEAD_TOKENS"


@pytest.mark.parametrize(
    ("tokens_per_char", "sample"),
    [
        (REAL_TOKENS_PER_CHAR, "I changed the parser in a few places. " * 300),
        (
            ID_DENSE_TOKENS_PER_CHAR,
            "v1.23.456 12.3% #12345 a1b2c3d4e5 run 4532123456 " * 250,
        ),
    ],
    ids=["real-replies", "id-dense"],
)
def test_the_largest_prompt_keryx_can_send_fits_the_context_it_asks_for(tokens_per_char, sample):
    sent = model_input(sample)
    worst = OVERHEAD_TOKENS + tokens_per_char * len(sent) + NUM_PREDICT
    assert worst <= NUM_CTX - HEADROOM_TOKENS
    if tokens_per_char == REAL_TOKENS_PER_CHAR:
        assert len(sent) > MAX_INPUT_CHARS - 50


def _unframe(prompt: str) -> str:
    return prompt.removeprefix("Message to rewrite:\n<message>\n").removesuffix("\n</message>")


def test_overflow_retries_once_with_a_proportional_cut(slow_ollama):
    # 4077: a prompt Ollama 0.35.0 accepted with no room left to answer (2026-12-10).
    SlowOllama.load_seconds = 0.0
    SlowOllama.prompt_eval_counts = [4077, 3800]
    SlowOllama.replies = ["Stale truncated summary.", "I fixed the parser."]
    reply = "I changed the parser in a few places. " * 200 + "Should the old name stay?"
    line, path = spoken(reply, OllamaClient("m", host=slow_ollama))
    assert (line, path) == ("I fixed the parser.", "model")
    chats = [
        b for p, b in zip(SlowOllama.requests, SlowOllama.bodies, strict=True) if p == "/api/chat"
    ]
    assert len(chats) == 2
    first_msg = _unframe(chats[0]["messages"][-1]["content"])
    second_msg = _unframe(chats[1]["messages"][-1]["content"])
    expected_cap = int(len(first_msg) * INPUT_TOKEN_BUDGET / (4077 - OVERHEAD_TOKENS) * 0.98)
    assert len(second_msg) <= expected_cap < len(first_msg)
    assert second_msg.startswith(reply[:4])
    assert second_msg.endswith(reply[-4:])


@pytest.mark.parametrize("prompt_tokens", [1879, ROOM_TOKENS - 1])
def test_a_reply_that_fits_is_sent_exactly_once(prompt_tokens):
    client = FakeClient(prompt_tokens=[prompt_tokens])
    assert spoken(LONG, client) == ("I fixed it. Please review the PR.", "model")
    assert len(client.prompts) == 1


def test_overflow_retries_at_most_once_even_if_second_call_reaches_room():
    client = FakeClient(
        reply=["First.", "Second.", "Third."],
        prompt_tokens=[ROOM_TOKENS, ROOM_TOKENS + 50, 1000],
    )
    reply = "I changed the parser in a few places. " * 200 + "Should the old name stay?"
    assert spoken(reply, client) == ("Second.", "model")
    assert len(client.prompts) == 2
    assert len(_unframe(client.prompts[1])) < len(_unframe(client.prompts[0]))


@pytest.mark.parametrize(
    "dense",
    [
        "0123456789 " * 600,
        "0 1 2 3 4 " * 600,
        "a1b2c3d4e5 " * 600,
        "αβγδεζηθικ " * 600,
    ],
    ids=["digits", "spaced-digits", "hex", "non-ascii"],
)
def test_dense_inputs_are_trimmed_before_reaching_the_model(dense):
    sent = model_input(dense)
    assert 0 < len(sent) < MAX_INPUT_CHARS - 500


def test_prose_with_numbers_keeps_the_full_input_cap():
    prose = ("Fixed bug #1234 in release v2.3.4 and ran all 118 tests in 4.2s. " * 90)[
        :MAX_INPUT_CHARS
    ]
    assert len(prose) == MAX_INPUT_CHARS
    assert model_input(prose) == prose


@pytest.mark.parametrize("max_chars", range(1, 9))
def test_tiny_max_chars_never_slices_the_whole_string(max_chars):
    assert len(model_input("hello world " * 50, max_chars=max_chars)) <= max_chars


def test_chat_and_warm_pin_the_context_window(slow_ollama):
    SlowOllama.load_seconds = 0.0
    client = OllamaClient("m", host=slow_ollama)
    assert client.generate("hi", "sys") == "I fixed the parser."
    by_path = dict(zip(SlowOllama.requests, SlowOllama.bodies, strict=True))
    assert by_path["/api/generate"]["options"]["num_ctx"] == NUM_CTX
    assert by_path["/api/chat"]["options"]["num_ctx"] == NUM_CTX
    assert by_path["/api/chat"]["options"]["num_predict"] == NUM_PREDICT


def test_a_huge_reply_is_capped_before_it_reaches_the_model(slow_ollama):
    SlowOllama.load_seconds = 0.0
    huge = "I changed the parser in a few places. " * 1000
    assert len(huge) > 5 * MAX_INPUT_CHARS
    spoken_line(huge, OllamaClient("m", host=slow_ollama))
    chat = next(
        b for p, b in zip(SlowOllama.requests, SlowOllama.bodies, strict=True) if p == "/api/chat"
    )
    sent = chat["messages"][-1]["content"]
    message = _unframe(sent)
    assert 0 < len(message) <= MAX_INPUT_CHARS


@pytest.mark.parametrize(
    "reply",
    [
        "Done. " + "b" * 5594 + ".",
        "Note: " + "x" * 6100,
        "I changed the parser. " * 400 + "Should the old name stay?",
    ],
)
def test_a_reply_over_the_cap_keeps_its_opening_and_its_close(reply):
    sent = model_input(reply)
    assert len(sent) <= MAX_INPUT_CHARS
    assert sent.startswith(reply[:4])
    assert sent.endswith(reply[-4:])


def test_a_reply_within_the_cap_reaches_the_model_whole():
    reply = "word " * (MAX_INPUT_CHARS // 5)
    assert model_input(reply) == reply


@pytest.mark.parametrize(
    ("value", "sent"),
    [
        ("5m", 300),
        ("0", 0),
        ("300", 300),
        ("90.5", 90.5),
        ("1h30m", 5400),
        ("1.5h", 5400),
        ("-1", -1),
        ("-1m", -1),
        (" 10m ", 600),
        ("9999999h", -1),
        ("1e10", -1),
    ],
)
def test_ollama_gets_keep_alive_as_seconds(value, sent):
    # A number always: Go's ParseDuration rejects strings this side cannot vouch for, and
    # Ollama overflows past about 9.2e9 s to a negative duration that unloads at once.
    assert ollama_keep_alive(value) == sent


@pytest.mark.parametrize(
    ("setting", "warm_sent", "chat_sent"),
    [("0", 300, 0), ("10m", 600, 600)],
)
def test_keep_alive_reaches_both_requests(slow_ollama, setting, warm_sent, chat_sent):
    SlowOllama.load_seconds = 0.0
    client = OllamaClient("m", slow_ollama, keep_alive=setting)
    assert client.generate("p", "s") == "I fixed the parser."
    assert SlowOllama.requests == ["/api/generate", "/api/chat"]
    assert [b["keep_alive"] for b in SlowOllama.bodies] == [warm_sent, chat_sent]
    assert SlowOllama.bodies[0]["keep_alive"] != 0
    assert SlowOllama.bodies[1]["keep_alive"] == chat_sent


def test_warm_with_keep_alive_zero_does_not_load(slow_ollama):
    SlowOllama.load_seconds = 0.0
    client = OllamaClient("m", slow_ollama, keep_alive="0")
    client.warm()
    assert SlowOllama.requests == []


def test_unload_sends_keep_alive_zero(slow_ollama):
    SlowOllama.load_seconds = 0.0
    OllamaClient("m", slow_ollama, keep_alive="5m").unload()
    assert SlowOllama.requests == ["/api/generate"]
    assert SlowOllama.bodies[0]["keep_alive"] == 0


def test_generate_with_keep_alive_zero_loads_under_load_timeout_then_unloads(slow_ollama):
    SlowOllama.load_seconds = 1.0
    SlowOllama.chat_seconds = 0.0
    client = OllamaClient("m", slow_ollama, timeout=0.3, load_timeout=5.0, keep_alive="0")
    assert client.generate("p", "s") == "I fixed the parser."
    assert SlowOllama.requests == ["/api/generate", "/api/chat"]
    assert SlowOllama.bodies[0]["keep_alive"] > 0
    assert SlowOllama.bodies[1]["keep_alive"] == 0


def test_generate_with_keep_alive_zero_unloads_when_chat_times_out_after_load(slow_ollama):
    SlowOllama.load_seconds = 0.0
    SlowOllama.chat_seconds = 1.0
    client = OllamaClient("m", slow_ollama, timeout=0.2, load_timeout=5.0, keep_alive="0")
    with pytest.raises(TimeoutError):
        client.generate("p", "s")
    assert SlowOllama.requests == ["/api/generate", "/api/chat", "/api/generate"]
    assert SlowOllama.bodies[0]["keep_alive"] > 0
    assert SlowOllama.bodies[2]["keep_alive"] == 0


def test_generate_with_keep_alive_zero_unloads_when_chat_errors_after_load(slow_ollama):
    SlowOllama.load_seconds = 0.0
    SlowOllama.errors = [(500, '{"error":"boom"}')]
    client = OllamaClient("m", slow_ollama, keep_alive="0")
    with pytest.raises(urllib.error.HTTPError):
        client.generate("p", "s")
    assert SlowOllama.requests == ["/api/generate", "/api/chat", "/api/generate"]
    assert SlowOllama.bodies[2]["keep_alive"] == 0


def test_generate_with_keep_alive_zero_does_not_unload_when_load_fails(slow_ollama):
    SlowOllama.load_seconds = 1.0
    client = OllamaClient("m", slow_ollama, timeout=0.2, load_timeout=0.2, keep_alive="0")
    with pytest.raises(TimeoutError):
        client.generate("p", "s")
    assert SlowOllama.requests == ["/api/generate"]


def test_generate_with_keep_alive_zero_bounds_unload_when_server_hangs_after_load():
    stop = threading.Event()
    calls: list[str] = []

    class HangingOllama(BaseHTTPRequestHandler):
        def do_POST(self):
            self.rfile.read(int(self.headers["Content-Length"]))
            calls.append(self.path)
            if len(calls) == 1:
                data = json.dumps({"done": True}).encode()
                self.send_response(200)
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)
                return
            stop.wait(15.0)

        def log_message(self, format, *args):
            pass

    server = QuietServer(("127.0.0.1", 0), HangingOllama)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        client = OllamaClient(
            "m",
            f"http://127.0.0.1:{server.server_address[1]}",
            timeout=0.2,
            load_timeout=10.0,
            keep_alive="0",
        )
        t0 = time.monotonic()
        line, path = spoken(LONG, client)
        elapsed = time.monotonic() - t0
    finally:
        stop.set()
        server.shutdown()
        server.server_close()
    assert calls == ["/api/generate", "/api/chat", "/api/generate"]
    assert path == "fallback"
    assert line.startswith("I changed the parser.")
    assert elapsed < client.timeout + UNLOAD_TIMEOUT + 1.0


def test_generate_with_positive_keep_alive_does_not_unload_on_chat_error(slow_ollama):
    SlowOllama.load_seconds = 0.0
    SlowOllama.errors = [(500, '{"error":"boom"}')]
    client = OllamaClient("m", slow_ollama, keep_alive="5m")
    with pytest.raises(urllib.error.HTTPError):
        client.generate("p", "s")
    assert SlowOllama.requests == ["/api/generate", "/api/chat"]


def test_spoken_reports_the_path_the_reply_took():
    assert spoken("Done.", FakeClient()) == ("Done.", "direct")
    assert spoken(LONG, None)[1] == "direct"
    assert spoken(LONG, FakeClient()) == ("I fixed it. Please review the PR.", "model")
    assert spoken(LONG, FakeClient(exc=urllib.error.URLError("x")))[1] == "fallback"
    assert spoken(LONG, FakeClient(reply="  "))[1] == "fallback"


def test_a_gate_reason_trims_the_reply_without_calling_the_model():
    client = FakeClient()
    line, path = spoken(LONG, client, gate=lambda: "RAM 10 MiB free < 2048")
    assert path == "trimmed: RAM 10 MiB free < 2048"
    assert line.startswith("I changed the parser.")
    assert len(line) <= SPOKEN_MAX_CHARS
    assert client.prompts == []


def test_a_gate_with_room_lets_the_model_run():
    client = FakeClient()
    assert spoken(LONG, client, gate=lambda: None)[1] == "model"
    assert len(client.prompts) == 1


def test_a_short_reply_never_asks_the_gate():
    def gate():
        raise AssertionError("asked")

    assert spoken("Done.", FakeClient(), gate=gate) == ("Done.", "direct")


def test_spoken_line_applies_the_gate():
    client = FakeClient()
    assert spoken_line(LONG, client, gate=lambda: "low").startswith("I changed the parser.")
    assert client.prompts == []


# Ollama 0.35.0's replies to a gemma3:4b prompt over num_ctx=4096 with "truncate": false, verbatim
# (2026-12-10): llama-server's carries the count, Ollama's own runner's does not.
OVERFLOW_400 = (
    '{"error":"{\\"error\\":{\\"code\\":400,\\"message\\":\\"request (4913 tokens) exceeds the '
    'available context size (4096 tokens), try increasing it\\",\\"type\\":\\"exceed_context_size'
    '_error\\",\\"n_prompt_tokens\\":4913,\\"n_ctx\\":4096}}"}'
)
LONGER_400 = (
    '{"error":"the prompt is longer than the context length currently available to the model; '
    "shorten the prompt, adjust the context length in settings, or use a model with a longer "
    'context length"}'
)
DENSE_REPLY = "I changed the parser in a few places. " * 200 + "Should the old name stay?"


def _chats():
    return [
        _unframe(b["messages"][-1]["content"])
        for p, b in zip(SlowOllama.requests, SlowOllama.bodies, strict=True)
        if p == "/api/chat"
    ]


def test_chat_asks_ollama_to_refuse_rather_than_truncate(slow_ollama):
    SlowOllama.load_seconds = 0.0
    OllamaClient("m", host=slow_ollama).generate("hi", "sys")
    chat = SlowOllama.bodies[SlowOllama.requests.index("/api/chat")]
    assert chat["truncate"] is False
    assert "truncate" not in chat["options"]


def test_a_refused_prompt_raises_its_token_count(slow_ollama):
    SlowOllama.load_seconds = 0.0
    SlowOllama.errors = [(400, OVERFLOW_400)]
    client = OllamaClient("m", host=slow_ollama)
    with pytest.raises(ContextOverflow) as caught:
        client.generate("hi", "sys")
    assert caught.value.prompt_tokens == 4913
    assert client.last_prompt_tokens == 4913


@pytest.mark.parametrize(
    ("error", "tokens"), [(OVERFLOW_400, 4913), (LONGER_400, 2 * NUM_CTX)], ids=["count", "none"]
)
def test_a_refused_prompt_is_cut_and_sent_once_more(slow_ollama, error, tokens):
    SlowOllama.load_seconds = 0.0
    SlowOllama.errors = [(400, error)]
    line, path = spoken(DENSE_REPLY, OllamaClient("m", host=slow_ollama))
    assert (line, path) == ("I fixed the parser.", "model")
    first, second = _chats()
    cap = int(len(first) * INPUT_TOKEN_BUDGET / (tokens - OVERHEAD_TOKENS) * 0.98)
    assert len(second) <= cap < len(first)
    assert second.startswith(DENSE_REPLY[:4])
    assert second.endswith(DENSE_REPLY[-4:])


def test_a_prompt_refused_twice_falls_back_after_one_retry(slow_ollama):
    SlowOllama.load_seconds = 0.0
    SlowOllama.errors = [(400, OVERFLOW_400), (400, OVERFLOW_400), (400, OVERFLOW_400)]
    line, path = spoken(DENSE_REPLY, OllamaClient("m", host=slow_ollama))
    assert (line, path) == (spoken(DENSE_REPLY, None)[0], "fallback")
    assert len(_chats()) == 2


@pytest.mark.parametrize(
    "error",
    [(400, '{"error":"invalid options"}'), (404, '{"error":"model \\"m\\" not found"}')],
    ids=["other-400", "404"],
)
def test_any_other_ollama_error_falls_back_without_a_retry(slow_ollama, error):
    SlowOllama.load_seconds = 0.0
    SlowOllama.errors = [error]
    assert spoken(DENSE_REPLY, OllamaClient("m", host=slow_ollama))[1] == "fallback"
    assert len(_chats()) == 1


class FailsOnRetry(FakeClient):
    """Overflows on the first call (by count or by refusal), then times out."""

    def __init__(self, first: int | Exception):
        super().__init__()
        self.first = first

    def generate(self, prompt, system):
        self.prompts.append(prompt)
        if len(self.prompts) > 1:
            raise TimeoutError("timed out")
        if isinstance(self.first, Exception):
            raise self.first
        self.last_prompt_tokens = self.first
        return "Stale."


@pytest.mark.parametrize("first", [ROOM_TOKENS, ContextOverflow(4913, "x")], ids=["count", "400"])
def test_a_retry_that_times_out_falls_back_like_the_first_call(first):
    client = FailsOnRetry(first)
    line, path = spoken(DENSE_REPLY, client)
    assert (line, path) == (spoken(DENSE_REPLY, None)[0], "fallback")
    assert len(client.prompts) == 2


def test_prose_with_hyphens_and_paths_keeps_the_full_input_cap():
    # A real 7912-character reply (counting aloud) was cut to 5119 characters at 1561 tokens.
    prose = (
        "Counted twenty-one, twenty-two, then edited src/keryx/summarize.py and re-ran. " * 80
    )[:MAX_INPUT_CHARS]
    assert model_input(prose) == prose


def test_an_overflow_relayed_under_another_status_still_retries(slow_ollama):
    SlowOllama.load_seconds = 0.0
    SlowOllama.errors = [(500, OVERFLOW_400)]
    assert spoken(DENSE_REPLY, OllamaClient("m", host=slow_ollama))[1] == "model"
    assert len(_chats()) == 2
