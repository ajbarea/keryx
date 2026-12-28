"""Shrink a reply to one or two spoken sentences with a local Ollama model."""

from __future__ import annotations

import contextlib
import http.client
import json
import math
import re
import urllib.error
import urllib.request
from collections.abc import Callable
from typing import Protocol

from keryx.config import Config, keep_alive_seconds
from keryx.headroom import DIRECT
from keryx.text import clean_for_speech, first_sentences

SYSTEM_PROMPT = (
    "You rewrite a coding assistant's message as one or two short sentences that the "
    "assistant will say out loud to the developer. Lead with the main outcome or decision. "
    "Keep who did what: 'I' is the assistant who wrote the message, 'you' is the developer; "
    "never attribute the developer's words or actions to 'I'. Keep a question a question: "
    "never turn an offer or question into a done action or pending work. Claim something is "
    "done only where the message marks it done; dropped or removed items are not done work. "
    "When the message drafts text for the developer to send, say 'here is a draft for you "
    "to send'. Keep pending work pending: if something is running, waiting, or planned, say so. "
    "Mention a request only if the message asks for something; never add a request. Never "
    "reply to the message, comment on it, or ask a question it did not ask. Use only facts "
    "from this message. No markdown, lists, code, file paths or ID numbers. At most 35 words. "
    "Output only the sentences."
)

# Made-up examples showing the shape of the task; deliberately unlike real replies so
# their wording has nothing to leak into.
EXAMPLES = (
    (
        "Status: Renamed the ocean-temperature column in the weather loader and updated "
        "both notebooks that read it. All 118 tests pass and the branch is pushed. One "
        "question: should the old column name stay as an alias for a release, or go now?",
        "I renamed the ocean temperature column and updated both notebooks; tests pass and "
        "it's pushed. Should the old name stay as an alias for a release, or go now?",
    ),
    (
        "The legacy parser is off the list. The bakery-orders export is done, but the staging "
        "deploy is still running. Here is a draft note for you to send: 'Export is updated.' "
        "Want me to check the logs next?",
        "The legacy parser is off the list and export is done, but staging is still running. "
        "Here is a draft note for you to send. Would you like me to check the logs next?",
    ),
)

# Ollama turns seconds into a Go duration, which overflows to negative (unload now) past
# about 9.2e9 s; anything that long means "keep it loaded", which is -1.
MAX_KEEP_ALIVE_SECONDS = 9e9
# An empty /api/generate with keep_alive=0 unloads immediately in Ollama; when keep_alive is 0,
# generate() loads with this positive window first so /api/chat can unload right after the reply.
WARM_DEFAULT_KEEP_ALIVE = 300


def ollama_keep_alive(value: str) -> float:
    """`keep_alive` as the seconds Ollama is sent: a number always, so Ollama never parses a
    duration string; -1 (keep loaded) for any negative or overlong value."""
    seconds = keep_alive_seconds(value)
    if seconds is None:
        seconds = keep_alive_seconds(Config().keep_alive) or 0.0
    if seconds < 0 or seconds > MAX_KEEP_ALIVE_SECONDS:
        return -1
    return int(seconds) if seconds == int(seconds) else seconds


# Ollama aborts a load when its client hangs up, so this must outlast a cold load:
# 4-14 s with the model file in the page cache, 44 s read from disk (2026-10-02).
LOAD_TIMEOUT = 120.0
GENERATE_TIMEOUT = 30.0
# Best-effort unload after a failed chat when keep_alive is 0: bound it to a few seconds so a
# stalled Ollama cannot hold up the spoken fallback for the full LOAD_TIMEOUT.
UNLOAD_TIMEOUT = 3.0

# Replies this short are spoken as-is; anything longer goes through the model.
DIRECT_MAX_CHARS = 200
SPOKEN_MAX_CHARS = 320

# Real replies run at most 0.32 tokens per character (40 replies, the longest 5325 characters,
# the largest prompt 1879 tokens: eval/tally-density.txt), so at MAX_INPUT_CHARS they would still
# fit NUM_CTX with NUM_PREDICT; text dense in IDs would overflow it, so model_input also caps by
# a token estimate and spoken retries once on a measured overflow (keryx#105).
NUM_CTX = 4096
NUM_PREDICT = 96
MAX_INPUT_CHARS = 5500
ELISION = " … "
# Measured on gemma3:4b with eval/density.py (eval/tally-density.txt, 2026-11-23): empty framed
# prompt is 469 tokens (+1 margin); HEADROOM_TOKENS keeps prompt + output clear of NUM_CTX.
OVERHEAD_TOKENS = 470
HEADROOM_TOKENS = 32
ROOM_TOKENS = NUM_CTX - NUM_PREDICT
INPUT_TOKEN_BUDGET = ROOM_TOKENS - OVERHEAD_TOKENS - HEADROOM_TOKENS

_PROSE_WORD = re.compile(r"[A-Za-z]+(?:'[A-Za-z]+)?[.,!?;:-]*")
_PIECE = re.compile(r"[A-Za-z]+|\d|\S")
# Ollama 0.12.6+ refuses a prompt over num_ctx with a 400 when `truncate` is false, instead of
# silently dropping its start (which hides the overflow: prompt_eval_count then reads num_ctx/2).
# llama-server's message carries the real count: "request (5232 tokens) exceeds the available
# context size (4096 tokens)" with "n_prompt_tokens":5232; Ollama's own runner says "the prompt
# is longer than the context length" with no count (checked on 0.35.0, 2026-12-10).
_OVERFLOW_COUNT = re.compile(r"n_prompt_tokens\W*(\d+)|request \((\d+) tokens\) exceeds")
_OVERFLOW_TEXT = ("exceed_context_size_error", "longer than the context length")


class ContextOverflow(ValueError):
    """Ollama refused the prompt as longer than NUM_CTX; `prompt_tokens` is its count, if given."""

    def __init__(self, prompt_tokens: int | None, detail: str) -> None:
        super().__init__(detail)
        self.prompt_tokens = prompt_tokens


def _overflow(detail: str) -> ContextOverflow | None:
    """The ContextOverflow an Ollama 400 body describes, or None for any other error."""
    match = _OVERFLOW_COUNT.search(detail)
    if match:
        return ContextOverflow(int(match.group(1) or match.group(2)), detail)
    if any(text in detail for text in _OVERFLOW_TEXT):
        return ContextOverflow(None, detail)
    return None


class Generator(Protocol):
    def generate(self, prompt: str, system: str) -> str: ...


class OllamaClient:
    def __init__(
        self,
        model: str,
        host: str = "http://localhost:11434",
        timeout: float = GENERATE_TIMEOUT,
        load_timeout: float = LOAD_TIMEOUT,
        keep_alive: str = Config().keep_alive,
    ):
        self.model = model
        self.host = host.rstrip("/")
        self.timeout = timeout
        self.load_timeout = load_timeout
        self.keep_alive = keep_alive
        self.last_prompt_tokens: int | None = None

    def generate(self, prompt: str, system: str) -> str:
        self.last_prompt_tokens = None
        keep_alive = ollama_keep_alive(self.keep_alive)
        # Load first under the long timeout; `timeout` then bounds generation alone.
        self._load(WARM_DEFAULT_KEEP_ALIVE if keep_alive == 0 else keep_alive)
        messages = [{"role": "system", "content": system}]
        for message, spoken in EXAMPLES:
            messages.append({"role": "user", "content": _framed(message)})
            messages.append({"role": "assistant", "content": spoken})
        messages.append({"role": "user", "content": prompt})
        body = {
            "model": self.model,
            "messages": messages,
            "stream": False,
            "think": False,
            "keep_alive": keep_alive,
            "truncate": False,
            "options": {"temperature": 0.2, "num_predict": NUM_PREDICT, "num_ctx": NUM_CTX},
        }
        req = urllib.request.Request(
            f"{self.host}/api/chat",
            data=json.dumps(body).encode(),
            headers={"Content-Type": "application/json"},
        )
        try:
            try:
                with DIRECT.open(req, timeout=self.timeout) as resp:
                    data = json.load(resp)
            except urllib.error.HTTPError as exc:
                # 400 on 0.35.0; any status whose body names an overflow counts, in case one
                # relays it.
                with exc:
                    overflow = _overflow(exc.read().decode("utf-8", "replace"))
                if overflow is None:
                    raise
                self.last_prompt_tokens = overflow.prompt_tokens
                raise overflow from exc
        except Exception:
            if keep_alive == 0:
                with contextlib.suppress(OSError, http.client.HTTPException, ValueError):
                    self.unload(timeout=min(self.load_timeout, UNLOAD_TIMEOUT))
            raise
        count = data.get("prompt_eval_count")
        if isinstance(count, int) and not isinstance(count, bool):
            self.last_prompt_tokens = count
        return data["message"]["content"]

    def warm(self) -> None:
        """Load the model now (an empty generate) so the next reply skips the cold load."""
        keep_alive = ollama_keep_alive(self.keep_alive)
        if keep_alive == 0:
            return
        self._load(keep_alive)

    def unload(self, timeout: float | None = None) -> None:
        """Hand the model's VRAM back now instead of when `keep_alive` runs out."""
        self._load(0, timeout=timeout)

    def _load(self, keep_alive: float, timeout: float | None = None) -> None:
        body = {
            "model": self.model,
            "keep_alive": keep_alive,
            "options": {"num_ctx": NUM_CTX},
        }
        req = urllib.request.Request(
            f"{self.host}/api/generate",
            data=json.dumps(body).encode(),
            headers={"Content-Type": "application/json"},
        )
        with DIRECT.open(req, timeout=self.load_timeout if timeout is None else timeout) as resp:
            resp.read()


def _framed(message: str) -> str:
    return f"Message to rewrite:\n<message>\n{message}\n</message>"


def _shrunk(length: int, budget: int, tokens: int) -> int:
    """A length below `length` scaled by `budget / tokens`, 2% under for the estimate's slack."""
    return min(length - 1, max(1, int(length * budget / max(1, tokens) * 0.98)))


def _estimate_tokens(text: str) -> int:
    """Conservative Gemma-3 token count: prose words near 0.4/char; any other word is split into
    letter runs (0.4/char), single digits and symbols (a token each, UTF-8 bytes beyond ASCII), so
    `twenty-one` or a file path costs near its real count while an ID costs one per character."""
    total = 0.0
    for word in text.split():
        if _PROSE_WORD.fullmatch(word):
            total += max(1.0, 0.4 * (len(word) + 1))
            continue
        total += 1
        for piece in _PIECE.findall(word):
            if piece.isascii() and piece.isalpha():
                total += max(1.0, 0.4 * len(piece))
            else:
                total += len(piece.encode("utf-8"))
    return math.ceil(total)


def _slice_ends(cleaned: str, max_chars: int) -> str:
    if len(cleaned) <= max_chars:
        return cleaned
    half = (max_chars - len(ELISION)) // 2
    if half < 1:  # cleaned[-0:] would be the whole string
        return cleaned[:max_chars]
    head = cleaned[:half].rsplit(" ", 1)[0]
    tail = cleaned[-half:].split(" ", 1)[-1]
    return f"{head}{ELISION}{tail}"


def model_input(
    cleaned: str,
    max_chars: int = MAX_INPUT_CHARS,
    max_tokens: int = INPUT_TOKEN_BUDGET,
) -> str:
    """`cleaned` whole when it fits `max_chars` and `max_tokens`, else its opening and its close,
    where a question to the developer usually sits."""
    cap = max_chars
    candidate = _slice_ends(cleaned, cap)
    while cap > 1:
        est = _estimate_tokens(candidate)
        if est <= max_tokens:
            return candidate
        # Scale from the produced length (word-boundary snapping can shorten it below `cap`).
        cap = max(1, min(cap - 1, _shrunk(len(candidate), max_tokens, est)))
        candidate = _slice_ends(cleaned, cap)
    return candidate


def spoken(
    reply: str, client: Generator | None, gate: Callable[[], str | None] | None = None
) -> tuple[str, str]:
    """The words to say for `reply` and the path that made them: "direct" (short, or no
    model), "model", "trimmed: <reason>" (`gate` said memory is low) or "fallback" (the
    model failed or said nothing)."""
    cleaned = clean_for_speech(reply)
    opening = first_sentences(cleaned, SPOKEN_MAX_CHARS)
    if len(cleaned) <= DIRECT_MAX_CHARS or client is None:
        return opening, "direct"
    reason = gate() if gate else None
    if reason:
        return opening, f"trimmed: {reason}"
    prompt_input = model_input(cleaned)
    try:
        try:
            out = client.generate(_framed(prompt_input), SYSTEM_PROMPT)
            prompt_tokens = getattr(client, "last_prompt_tokens", None)
            if not (
                isinstance(prompt_tokens, int)
                and not isinstance(prompt_tokens, bool)
                and prompt_tokens >= ROOM_TOKENS
            ):
                prompt_tokens = None
        except ContextOverflow as exc:
            # No count given: assume twice the context, so the retry halves the input.
            out, prompt_tokens = "", exc.prompt_tokens or 2 * NUM_CTX
        if prompt_tokens is not None and len(prompt_input) > 1:
            input_tokens = prompt_tokens - OVERHEAD_TOKENS
            tighter_cap = _shrunk(len(prompt_input), INPUT_TOKEN_BUDGET, input_tokens)
            out = client.generate(
                _framed(model_input(cleaned, max_chars=tighter_cap)),
                SYSTEM_PROMPT,
            )
    except (OSError, http.client.HTTPException, KeyError, ValueError, TypeError):
        return opening, "fallback"
    line = first_sentences(clean_for_speech(out).strip("\"' "), SPOKEN_MAX_CHARS)
    return (line, "model") if line else (opening, "fallback")


def spoken_line(
    reply: str, client: Generator | None, gate: Callable[[], str | None] | None = None
) -> str:
    """The words to say for `reply`: as-is if short, else the model's gist, else its opening."""
    return spoken(reply, client, gate)[0]
