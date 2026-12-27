"""Send one real LangSmith trace and confirm the prompt and reply are not in the outgoing data."""

import logging

import requests
from langchain_core.tracers.langchain import wait_for_all_tracers

from sentinel.config import get_settings
from sentinel.models import get_local_llm

MARKER = "PURPLEWALRUS"
sent: list[tuple[str, int, bytes]] = []
original = requests.Session.send


def spy(self, request, **kwargs):
    body = request.body or b""
    if hasattr(body, "to_string"):  # multipart encoder: read it, then send the same bytes
        body = request.body = body.to_string()
    elif hasattr(body, "read"):
        body = request.body = body.read()
    reply = original(self, request, **kwargs)
    body = body.encode() if isinstance(body, str) else body
    if request.headers.get("Content-Encoding") == "zstd":
        import zstandard

        body = zstandard.ZstdDecompressor().decompressobj().decompress(body)
    sent.append((f"{request.method} {request.url}", reply.status_code, body))
    return reply


requests.Session.send = spy
logging.basicConfig(level=logging.WARNING)
reply = get_local_llm(get_settings()).invoke(f"Repeat this word exactly: {MARKER}").text
assert MARKER in reply, "the model did not repeat the marker, so replies are not being tested"
wait_for_all_tracers()
posts = [s for s in sent if s[0].startswith(("POST", "PATCH"))]
for target, status, body in posts:
    print(target, status, f"{len(body)} bytes, names the model: {b'qwen3' in body}")
assert posts and all(200 <= status < 300 for _, status, _ in posts), "trace was not accepted"
assert any(b"qwen3" in body for *_, body in posts), "could not read the outgoing data"
assert not any(MARKER.encode() in body for *_, body in posts), "content LEAKED into the trace"
print("trace accepted; prompt and reply were not in it")
