"""Upload size budgeting: the 2026-12 playground redesign rejects the add
request with HTTP 400 "Maximum call stack size exceeded" once the
base64/JSON body reaches ~4 MiB (issue #8). That is ~3.00 MiB of raw
audio; the pre-redesign 25 MiB raw picker limit no longer describes what
the upload endpoint accepts. Our budget is 2.75 MiB raw plus a separate
base64 guard at 4 MiB - 16 KiB for JSON framing. History: a 2026-09-26
theory budgeted for base64 after an apparent hang, but at that time a
23 MiB raw file (~30.7 MiB base64) transcribed fine; the endpoint rule
changed in the December redesign, which this file's live probes confirm.
The theory-independent hardening (timeouts, idle watchdog, no-retry-on-
fatal-4xx, pre-flight gates) stays."""
from __future__ import annotations

import asyncio
import math
import re
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from mai2srt.config import (
    CHUNK_TARGET_SECONDS, COMPRESS_TARGET_BYTES, MAX_AUDIO_SECONDS,
    MAX_BASE64_BYTES, MAX_SINGLE_UPLOAD_SECONDS, MAX_UPLOAD_BYTES,
    MP3_BITRATE_MIN_BPS,
)
from mai2srt.transcribe import client
from mai2srt.transcribe.client import TranscribeError, _fatal_status_codes


# ------------------------------------------------------------- budget math

def test_budget_constants_coherent():
    # compression target sits under the raw limit with headroom
    assert COMPRESS_TARGET_BYTES < MAX_UPLOAD_BYTES
    # both budgets stay under the live-probed server cliffs: ~3 MiB raw and
    # ~4 MiB base64/JSON request body
    assert MAX_UPLOAD_BYTES < 3 * 1024 * 1024
    assert MAX_BASE64_BYTES < 4 * 1024 * 1024
    # a file at the raw budget must still pass the client's base64 gate
    assert MAX_UPLOAD_BYTES * 4 / 3 < MAX_BASE64_BYTES
    # floor bitrate fit: the longest single-upload audio must stay legal
    assert MAX_SINGLE_UPLOAD_SECONDS * (MP3_BITRATE_MIN_BPS / 8) < MAX_UPLOAD_BYTES
    # ...while chunks (never longer than the target) fit too
    assert CHUNK_TARGET_SECONDS * (MP3_BITRATE_MIN_BPS / 8) < MAX_UPLOAD_BYTES


# ------------------------------------------------------- pre-flight refusal

def test_upload_once_refuses_oversized_raw(tmp_path, monkeypatch):
    audio = tmp_path / "big.mp3"
    audio.write_bytes(b"\0" * 65536)
    monkeypatch.setattr(client, "MAX_UPLOAD_BYTES", 1024)  # tiny ceiling

    async def run():
        # page is never touched: the guard fires before any evaluate
        return await client._upload_once(
            None, audio, "audio/mpeg",
            diarize=True, keep=True, title="t")

    try:
        asyncio.run(run())
        raised = None
    except TranscribeError as e:
        raised = e
    assert raised is not None
    assert "raw" in str(raised) and "upload limit" in str(raised)


def test_upload_once_refuses_oversized_base64(tmp_path, monkeypatch):
    audio = tmp_path / "tiny.mp3"
    audio.write_bytes(b"\0" * 3000)          # base64 -> 4000 chars
    monkeypatch.setattr(client, "MAX_UPLOAD_BYTES", 100_000)
    monkeypatch.setattr(client, "MAX_BASE64_BYTES", 3999)

    async def run():
        return await client._upload_once(
            None, audio, "audio/mpeg",
            diarize=True, keep=True, title="t")

    with pytest.raises(TranscribeError) as ei:
        asyncio.run(run())
    assert "base64" in str(ei.value) and "upload limit" in str(ei.value)


# ---------------------------------------------------------- retry behaviour

def test_fatal_4xx_extraction():
    m = ("stage=add create=200 create_body=ok add=413 "
         "add_body=Request body too large")
    assert _fatal_status_codes(m) == [413]
    # transient / auth codes never count as fatal
    assert _fatal_status_codes("stage=add add=429 add_body=slow down") == []
    assert _fatal_status_codes("stage=create create=401") == []
    assert _fatal_status_codes("stream HTTP 500: boom") == []
    assert _fatal_status_codes("stream HTTP 413: nope") == [413]


def test_server_stack_400_is_recognised():
    m = ('stage=add create=200 add=400 add_body=[{"error":{"message":'
         '"Maximum call stack size exceeded","code":-32600}}]')
    assert client.is_server_stack_rejection(m)
    assert not client.is_server_stack_rejection(
        "stage=add create=200 add=400 add_body=Bad Request")
    assert not client.is_server_stack_rejection(
        "stage=add create=200 add=500 add_body=Maximum call stack size exceeded")


def test_transcribe_file_maps_server_stack_400(monkeypatch):
    calls = {"n": 0}

    async def fake_upload(*a, **k):
        calls["n"] += 1
        raise TranscribeError(
            'stage=add create=200 add=400 add_body=[{"error":{"message":'
            '"Maximum call stack size exceeded","code":-32600}}]')

    monkeypatch.setattr(client, "_upload_once", fake_upload)
    monkeypatch.setattr(client, "RETRY_BACKOFF_S", (0, 0, 0))
    with pytest.raises(TranscribeError) as ei:
        asyncio.run(client.transcribe_file(None, Path("x.mp3"), "audio/mpeg"))
    assert calls["n"] == 1
    assert ei.value.code == "err.upload_server_limit"


def test_new_site_request_headers_are_present():
    # issue #8: the redesigned frontend sends these extra headers. They are
    # not strictly what unblocked uploads during probing, but matching them
    # is a low-risk alignment with the current client.
    assert "X-Requested-With" in client.CREATE_ADD_JS
    assert "X-Requested-With" in client.DELETE_JS
    assert "traceparent" in client.STREAM_JS
    assert re.fullmatch(r"00-[0-9a-f]{32}-[0-9a-f]{16}-01",
                        client._traceparent())


def test_transcribe_file_short_circuits_on_413(monkeypatch):
    calls = {"n": 0}

    async def fake_upload(*a, **k):
        calls["n"] += 1
        raise TranscribeError(
            "stage=add create=200 add=413 add_body=Request body too large")

    monkeypatch.setattr(client, "_upload_once", fake_upload)
    monkeypatch.setattr(client, "RETRY_BACKOFF_S", (0, 0, 0))

    try:
        asyncio.run(client.transcribe_file(None, Path("x.mp3"), "audio/mpeg"))
        raised = None
    except TranscribeError as e:
        raised = e
    assert raised is not None and "not retrying" in str(raised)
    assert calls["n"] == 1          # no blind re-uploads of a dead body


def test_transcribe_file_retries_transient(monkeypatch):
    calls = {"n": 0}

    async def fake_upload(*a, **k):
        calls["n"] += 1
        if calls["n"] < 3:
            raise TranscribeError("stage=add create=200 add=0 add_body=timeout")
        return "ok"

    monkeypatch.setattr(client, "_upload_once", fake_upload)
    monkeypatch.setattr(client, "RETRY_BACKOFF_S", (0, 0, 0))
    assert asyncio.run(
        client.transcribe_file(None, Path("x.mp3"), "audio/mpeg")) == "ok"
    assert calls["n"] == 3


# --------------------------------------------------------- chunk triggering

def test_chunk_trigger_is_far_below_site_duration_limit():
    # the upload-budget duration cap sits between the chunk target and the
    # site gate, and well below the old diarization-safe 32-min report
    assert CHUNK_TARGET_SECONDS < MAX_SINGLE_UPLOAD_SECONDS < MAX_AUDIO_SECONDS
    # 3300s and 3000s are far over the 5.5-min single-upload cap -> multiple
    # balanced pieces; the count follows the planner's target
    from mai2srt.media.chunk import plan_chunks
    assert len(plan_chunks(3300.0, []).pieces) == math.ceil(
        3300.0 / CHUNK_TARGET_SECONDS)
    assert len(plan_chunks(3000.0, []).pieces) == math.ceil(
        3000.0 / CHUNK_TARGET_SECONDS)
    # exactly the target -> 1 piece
    assert len(plan_chunks(CHUNK_TARGET_SECONDS, []).pieces) == 1
