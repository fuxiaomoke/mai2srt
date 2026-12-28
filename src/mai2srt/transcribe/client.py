"""Playground API client — the M0-validated call chain, hardcoded.

Protocol facts (all verified by the 2026-09-22 spike, see RESEARCH.md):
- tRPC batch format: POST /api/trpc/<proc>?batch=1 with body {"0": {…}}
  (NO superjson wrapper)
- audio upload is base64-in-JSON via conversations.addAudioPromptAndInitResponse
- /api/chat/stream (SSE) emits {rich_transcription} among its data events;
  an x-request-id header is expected
- the backend silently strips unknown fields; the only accepted knob is
  {diarize}, and it is ONE-WAY: sending false (or omitting it) still
  returns diarized output (live-verified 2026-09-26) -- speaker
  separation cannot be disabled server-side
- server-side gate: .mp3/.wav only, plus the pre-redesign 3615 s duration
  gate. A post-redesign probe took a 61-minute low-rate WAV through upload
  and into the speech check (no duration rejection); the ~4 MiB body cliff
  binds first now. The redesigned add endpoint rejects requests whose
  base64/JSON body reaches ~4 MiB with HTTP 400 "Maximum call stack size
  exceeded" (issue #8; live-probed 2026-12-27: 2.9993 MiB raw -> 200,
  3.0000 MiB raw -> 400). Our own budget is 2.75 MiB raw, and the encoded
  payload is guarded separately against the ~4 MiB body cliff.
- conversations.delete cleans the account after use
"""
from __future__ import annotations

import asyncio
import json
import logging
import re
import time
import uuid
from dataclasses import dataclass
from pathlib import Path

from playwright.async_api import Page

from ..config import (
    BASE_URL, MAX_BASE64_BYTES, MAX_UPLOAD_BYTES, MODEL_ID, RETRY_BACKOFF_S,
    UPLOAD_ATTEMPTS,
)

log = logging.getLogger("mai2srt.client")

TRPC = f"{BASE_URL}/api/trpc"

#: replaced by the live conversation id inside the page JS
CONV_TOKEN = "__MAI2SRT_CONV_ID__"


def _traceparent() -> str:
    """Fresh W3C trace-context value for /api/chat/stream (the new site
    sends one; the format is 00-<32 hex trace-id>-<16 hex parent-id>-01)."""
    return f"00-{uuid.uuid4().hex}-{uuid.uuid4().hex[:16]}-01"


class TranscribeError(RuntimeError):
    """One upload attempt failed; message carries the stage + raw body.

    ``str(exc)`` stays the technical English message -- it is what the logs,
    the detail stream and the retry logic's own classifiers read. A ``code``
    adds the short human sentence the UI shows instead of a protocol dump
    (see messages.user_message); a raise site that omits it simply shows the
    raw message, which beats hiding the reason behind "something failed".
    """

    def __init__(self, message: str, code: str | None = None,
                 **params: object) -> None:
        super().__init__(message)
        self.code = code
        self.params = params

    #: True/False when a conversation was created and cleanup was attempted
    #: (so the caller can keep the "leave no trace" promise even on the error
    #: path); None when there was nothing to delete or ``keep`` was requested.
    cleanup_ok: bool | None = None


class BiometricConsentRequired(TranscribeError):
    """The account has not accepted the playground biometric notice.

    Raised on the 451 ``biometric-consent-required`` gate (audio counts as
    biometric data under BIPA): no retry can fix it until the acceptance
    is recorded server-side. The message tells the user where to accept.
    """


#: the one consent kind mai2srt needs: uploading an audio file
CONSENT_KIND = "audio-upload"


def is_biometric_rejection(msg: str) -> bool:
    """True when an _upload_once error message is the biometric gate.

    The playground rejects gated audio with HTTP 451 + code
    ``biometric-consent-required`` in the body; _upload_once embeds the
    raw body in its TranscribeError, so the code string is the marker.
    """
    return "biometric-consent-required" in msg


@dataclass
class UploadResult:
    rich: dict
    conversation_id: str
    request_id: str | None
    #: None = keep requested (no cleanup attempted); True/False = the
    #: post-transcription conversation delete succeeded / failed. Surfaced
    #: because "leave no trace" is a promise the user must be able to trust.
    cleanup_ok: bool | None = None
    #: the server answered "No speech was found in this audio" (HTTP 422).
    #: That is a valid EMPTY transcription of this piece -- not an upload
    #: failure -- so the caller must not treat the empty ``rich`` as a
    #: protocol regression (issue #5).
    no_speech: bool = False


# --------------------------------------------------------------------------
# request builders
# --------------------------------------------------------------------------

def _create_body(title: str, model_id: str) -> dict:
    return {"0": {"title": title, "modelId": model_id}}


def _add_body(conversation_id: str, audio_b64: str, mime: str,
              name: str, model_id: str) -> dict:
    return {"0": {
        "conversationId": conversation_id,
        "modelId": model_id,
        "audioBase64": audio_b64,
        "audioMimeType": mime,
        "audioFileName": name,
        "lastMessageId": None,
    }}


def _stream_body(conversation_id: str, pending_model_message_id: str,
                 model_id: str, transcript_mode: str = "verbatim",
                 hotwords: str = "", diarize: bool = True) -> dict:
    # ALWAYS send the explicit boolean: an absent/empty transcribeOptions
    # makes the server default to diarize ON (live-verified 2026-09-26:
    # --no-diarize used to send {} and still got 2 speakers back)
    #
    # transcriptMode is sent explicitly too (verbatim is the site's default,
    # but pinning it means a server-side default change cannot silently alter
    # every future transcript). hotwords only exists on 2.5 (supportsContext);
    # it is omitted when empty, exactly like the site's own client does.
    options: dict = {"diarize": diarize, "transcriptMode": transcript_mode}
    if hotwords:
        options["hotwords"] = hotwords
    return {
        "conversationId": conversation_id,
        "modelId": model_id,
        "pendingModelMessageId": pending_model_message_id,
        "isFirstMessage": True,
        "transcribeOptions": options,
    }


def _delete_body(conversation_id: str) -> dict:
    return {"0": {"id": conversation_id}}


# --------------------------------------------------------------------------
# in-page JS
# --------------------------------------------------------------------------

CREATE_ADD_JS = """
async (args) => {
  // every post carries a hard timeout: an unbounded fetch on an oversized
  // or wedged request hung page.evaluate forever (the 2026-09-26 incident
  // showed up as "transcription never returns"); status 0 = aborted
  const post = async (url, body) => {
    const ctl = new AbortController();
    const timer = setTimeout(() => ctl.abort('timeout'), args.timeoutMs);
    try {
      const r = await fetch(url, {method: 'POST',
        headers: {'Content-Type': 'application/json',
                  'X-Requested-With': 'XMLHttpRequest'},
        body: JSON.stringify(body), signal: ctl.signal});
      return {status: r.status, text: await r.text()};
    } catch (e) {
      return {status: 0, text: String(e && e.message || e)};
    } finally { clearTimeout(timer); }
  };
  const findConversationId = (obj) => {
    const stack = [obj];
    while (stack.length) {
      const cur = stack.shift();
      if (cur && typeof cur === 'object') {
        if (typeof cur.id === 'string' && (cur.title !== undefined || cur.name !== undefined)) return cur.id;
        if (typeof cur.conversationId === 'string') return cur.conversationId;
        for (const v of Object.values(cur)) stack.push(v);
      }
    }
    return null;
  };
  const create = await post(args.createUrl, args.createBody);
  if (create.status !== 200) return {stage: 'create', create, convId: null};
  let convId = null;
  try { convId = findConversationId(JSON.parse(create.text)); } catch (e) {}
  if (!convId) return {stage: 'create-id', create, convId: null};
  const addBody = JSON.parse(
    JSON.stringify(args.addBody).split('__MAI2SRT_CONV_ID__').join(convId));
  const add = await post(args.addUrl, addBody);
  return {stage: add.status === 200 ? 'ready' : 'add', create, add, convId};
}
"""

STREAM_JS = """
async (args) => {
  // idle watchdog, not an absolute cap: a 60-min transcription may stream
  // for many minutes, but SILENCE means the request is wedged -- abort so
  // the retry loop (and the user) get an error instead of a hang
  const ctl = new AbortController();
  let idleTimer = null;
  const kick = () => {
    if (idleTimer) clearTimeout(idleTimer);
    idleTimer = setTimeout(() => ctl.abort('stream idle'), args.idleMs);
  };
  kick();
  try {
    const headers = {'Content-Type': 'application/json',
                     'x-request-id': args.requestId,
                     'traceparent': args.traceparent};
    const r = await fetch(args.streamUrl, {method: 'POST', headers,
      body: JSON.stringify(args.streamBody), signal: ctl.signal});
    const status = r.status;
    let sse = '';
    if (r.body) {
      const reader = r.body.getReader();
      const dec = new TextDecoder();
      for (;;) {
        const {done, value} = await reader.read();
        if (done) break;
        kick();
        sse += dec.decode(value, {stream: true});
      }
      sse += dec.decode();
    } else {
      sse = await r.text();
    }
    return {status, sse};
  } catch (e) {
    return {status: 0, sse: String(e && e.message || e)};
  } finally {
    if (idleTimer) clearTimeout(idleTimer);
  }
}
"""

DELETE_JS = """
async (a) => {
  const r = await fetch(a.url, {method: 'POST',
    headers: {'Content-Type': 'application/json',
              'X-Requested-With': 'XMLHttpRequest'},
    body: JSON.stringify(a.body)});
  return {status: r.status, text: (await r.text()).slice(0, 500)};
}
"""

#: one fetch for both consent verbs (issue #1: GET reports whether the
#: account still owes the biometric notice, POST records the acceptance)
CONSENT_JS = """
async (a) => {
  const r = await fetch(a.url, {method: a.method,
    headers: {'Content-Type': 'application/json'},
    body: a.body === null ? undefined : JSON.stringify(a.body)});
  return {status: r.status, text: (await r.text()).slice(0, 500)};
}
"""


# --------------------------------------------------------------------------
# response helpers
# --------------------------------------------------------------------------

def _deep_find(obj, pred):
    if isinstance(obj, dict):
        if pred(obj):
            return obj
        for v in obj.values():
            r = _deep_find(v, pred)
            if r is not None:
                return r
    elif isinstance(obj, list):
        for v in obj:
            r = _deep_find(v, pred)
            if r is not None:
                return r
    return None


def parse_sse(text: str) -> dict:
    """SSE -> {request_id, warnings[], rich, segments, text, data_events}."""
    out: dict = {"request_id": None, "warnings": [], "rich": None,
                 "segments": None, "text": "", "data_events": 0}
    parts: list[str] = []
    pending_event = None
    for line in text.splitlines():
        if not line or line == "\r":
            pending_event = None
            continue
        if line.startswith("event: "):
            pending_event = line[7:].strip()
            continue
        if not line.startswith("data: "):
            continue
        data = line[6:].strip()
        if pending_event == "request_id":
            try:
                out["request_id"] = (json.loads(data) or {}).get("requestId")
            except Exception:  # noqa: BLE001
                pass
            pending_event = None
            continue
        if pending_event == "warning":
            out["warnings"].append(data[:500])
            pending_event = None
            continue
        if data == "[DONE]":
            continue
        try:
            j = json.loads(data)
        except Exception:  # noqa: BLE001
            continue
        out["data_events"] += 1
        if not isinstance(j, dict):
            continue
        if isinstance(j.get("rich_transcription"), dict):
            out["rich"] = j["rich_transcription"]
        if isinstance(j.get("transcription_segments"), list):
            out["segments"] = j["transcription_segments"]
        if isinstance(j.get("delta"), str) and j.get("type") == "text":
            parts.append(j["delta"])
        else:
            ch = j.get("choices")
            if isinstance(ch, list) and ch:
                delta = (ch[0] or {}).get("delta") or {}
                if isinstance(delta.get("content"), str):
                    parts.append(delta["content"])
    out["text"] = "".join(parts)
    return out


# --------------------------------------------------------------------------
# the biometric-consent gate (issue #1)
# --------------------------------------------------------------------------

async def _consent_fetch(page: Page, method: str, kind: str) -> dict:
    res = await page.evaluate(CONSENT_JS, {
        "url": (f"{BASE_URL}/api/biometric-consent?kind={kind}"
                if method == "GET" else f"{BASE_URL}/api/biometric-consent"),
        "method": method,
        "body": None if method == "GET" else {"kind": kind},
    })
    status = res.get("status")
    text = str(res.get("text"))[:500]
    if status != 200:
        raise TranscribeError(
            f"consent {method} HTTP {status}: {text}",
            code="err.consent_http", status=status)
    try:
        return json.loads(res.get("text") or "{}")
    except ValueError:
        raise TranscribeError(f"consent {method} returned non-JSON: {text}",
                              code="err.consent_bad_response") from None


async def consent_status(page: Page, kind: str = CONSENT_KIND) -> dict:
    """GET /api/biometric-consent -> {"needed":bool,"jurisdiction":...}."""
    return await _consent_fetch(page, "GET", kind)


async def accept_biometric_consent(page: Page, kind: str = CONSENT_KIND) -> dict:
    """POST /api/biometric-consent — the same call the site's own consent
    dialog makes. The acceptance lives on the account server-side, so it
    outlives this page/session and unblocks headless uploads for good."""
    return await _consent_fetch(page, "POST", kind)


# --------------------------------------------------------------------------
# the upload flow
# --------------------------------------------------------------------------

async def _upload_once(page: Page, audio: Path, mime: str, *,
                       model_id: str = MODEL_ID,
                       transcript_mode: str = "verbatim",
                       hotwords: str = "",
                       diarize: bool = True, keep: bool = False,
                       title: str) -> UploadResult:
    raw = audio.read_bytes()
    import base64
    b64 = base64.b64encode(raw).decode("ascii")
    name = audio.name
    # Two belt-and-suspenders gates; prepare()/compression should make both
    # unreachable. The raw budget is our safety margin under the server's
    # ~4 MiB base64/JSON body cliff (issue #8); the base64 gate catches
    # container overhead + JSON framing before the server does.
    if len(raw) > MAX_UPLOAD_BYTES:
        raise TranscribeError(
            f"audio is %.2f MiB raw, over the %.2f MiB upload limit — "
            "size-budget bug, please report"
            % (len(raw) / 1024 / 1024, MAX_UPLOAD_BYTES / 1024 / 1024),
            code="err.upload_too_big", size=len(raw) / 1024 / 1024)
    if len(b64) > MAX_BASE64_BYTES:
        raise TranscribeError(
            f"audio base64 is %.2f MiB, over the %.2f MiB upload limit — "
            "size-budget bug, please report"
            % (len(b64) / 1024 / 1024, MAX_BASE64_BYTES / 1024 / 1024),
            code="err.upload_too_big", size=len(b64) / 1024 / 1024)
    log.info("uploading %s (%.2f MiB raw, %.2f MiB b64, %s)", name,
             len(raw) / 1024 / 1024, len(b64) / 1024 / 1024, mime)

    res1 = await page.evaluate(CREATE_ADD_JS, {
        "createUrl": f"{TRPC}/conversations.create?batch=1",
        "createBody": _create_body(title, model_id),
        "addUrl": f"{TRPC}/conversations.addAudioPromptAndInitResponse?batch=1",
        "addBody": _add_body(CONV_TOKEN, b64, mime, name, model_id),
        "timeoutMs": 240_000,
    })
    stage = res1.get("stage")
    create = res1.get("create") or {}
    add = res1.get("add") or {}
    # the conversation can exist even when the add step failed: keep the id
    # BEFORE the gate so the finally below can delete it either way
    conv_id = res1.get("convId")
    cleanup_ok: bool | None = None
    try:
        try:
            if stage != "ready":
                raise TranscribeError(
                    f"stage={stage} create={create.get('status')} "
                    f"create_body={str(create.get('text'))[:200]} "
                    f"add={add.get('status')} add_body={str(add.get('text'))[:300]}",
                    code="err.upload_step_failed",
                    status=add.get("status") or create.get("status"))

            add_json = json.loads(add.get("text") or "{}")
            d = _deep_find(add_json,
                           lambda x: "userMessage" in x and "modelMessage" in x)
            model_msg_id = (((d or {}).get("modelMessage") or {}).get("id")
                            if d else None)
            if not model_msg_id:
                raise TranscribeError(
                    f"cannot find modelMessage.id in add response: "
                    f"{str(add.get('text'))[:300]}",
                    code="err.upload_protocol")

            request_id = str(uuid.uuid4())
            res2 = await page.evaluate(STREAM_JS, {
                "streamUrl": f"{BASE_URL}/api/chat/stream",
                "streamBody": _stream_body(
                    conv_id, model_msg_id, model_id, transcript_mode,
                    hotwords, diarize),
                "requestId": request_id,
                "traceparent": _traceparent(),
                "idleMs": 180_000,
            })
            if res2["status"] != 200:
                raise TranscribeError(
                    f"stream HTTP {res2['status']}: {res2['sse'][:300]}",
                    code="err.stream_failed", status=res2["status"])
            parsed = parse_sse(res2["sse"])
            if parsed["rich"] is None:
                raise TranscribeError(
                    "no rich_transcription in stream "
                    f"(events={parsed['data_events']}, "
                    f"warnings={parsed['warnings']}, "
                    f"text={parsed['text'][:200]})",
                    code="err.stream_protocol")
        finally:
            # ALWAYS delete: a failure after conversations.create (the 422 of
            # issue #5 did exactly this) used to skip the delete and leave an
            # orphan conversation on the account, breaking "leave no trace"
            cleanup_ok = await _cleanup_conversation(page, conv_id, keep)
    except TranscribeError as e:
        e.cleanup_ok = cleanup_ok
        raise

    return UploadResult(rich=parsed["rich"], conversation_id=conv_id,
                        request_id=parsed["request_id"], cleanup_ok=cleanup_ok)


async def _cleanup_conversation(page: Page, conv_id: str | None,
                                keep: bool) -> bool | None:
    """Delete the conversation this upload created ("leave no trace").

    Returns None when nothing was created or ``keep`` asked to retain it,
    True/False otherwise. Best effort by design: a cleanup failure is logged
    and reported, never raised -- losing the transcript over it would be worse
    than the leftover record.
    """
    if keep or not conv_id:
        return None
    try:
        dres = await page.evaluate(DELETE_JS, {
            "url": f"{TRPC}/conversations.delete?batch=1",
            "body": _delete_body(conv_id),
        })
        ok = dres.get("status") == 200
        if ok:
            log.info("cleanup delete -> 200 (conversation removed)")
        else:
            log.warning("cleanup delete -> %s: %s",
                        dres.get("status"), str(dres.get("text"))[:200])
        return ok
    except Exception as e:  # noqa: BLE001 — cleanup is best effort
        log.warning("cleanup delete failed (non-fatal): %s", e)
        return False


#: 4xx codes worth another attempt: auth (reauth flow handles 401/403 and
#: retries immediately; without reauth they fall back to the blind retry,
#: the historic behaviour) and the transient-by-definition 408/429
_RETRYABLE_4XX = {401, 403, 408, 429}


def _status_codes(msg: str) -> list[int]:
    """HTTP codes embedded in an _upload_once error message (the add/create
    step and the SSE stream step report theirs in different shapes)."""
    codes = [int(c) for c in re.findall(r"(?:add|create)=(\d{3})", msg)]
    codes += [int(c) for c in re.findall(r"stream HTTP (\d{3})", msg)]
    return codes


def _fatal_status_codes(msg: str) -> list[int]:
    """HTTP codes embedded in an _upload_once error message that make the
    failure deterministic (retrying just re-sends the same oversized body)."""
    return [c for c in _status_codes(msg)
            if 400 <= c < 500 and c not in _RETRYABLE_4XX]


#: the playground's content-level answer to a speechless piece ("No speech
#: was found in this audio. Check the recording isn't silent, ..."). Matched
#: on a distinctive fragment of the body, never on the status alone: an
#: unrelated 422 must keep failing loudly.
_NO_SPEECH_MARKER = "no speech"


def is_no_speech_rejection(msg: str) -> bool:
    """True when an _upload_once error is the server's "this piece is silent".

    A 422 carries that meaning only together with the body: the audio holds no
    speech, so the correct transcription is EMPTY. That makes it a result, not
    a failure -- no retry can conjure words out of silence, and refusing the
    whole run over it threw away every other piece that transcribed fine
    (issue #5).
    """
    return 422 in _status_codes(msg) and _NO_SPEECH_MARKER in msg.lower()


#: the 2026-12 redesign's oversized-request failure: addAudioPromptAndInitResponse
#: wraps a server-side parse overflow as HTTP 400 with this fragment (issue #8).
_SERVER_STACK_MARKER = "maximum call stack size exceeded"


def is_server_stack_rejection(msg: str) -> bool:
    """True for the known HTTP 400 "Maximum call stack size exceeded" failure.

    The new upload budget should keep us away from it; matching it gives the
    user a specific explanation (and an "update the app" hint) instead of the
    generic fatal-4xx text.
    """
    return 400 in _status_codes(msg) and _SERVER_STACK_MARKER in msg.lower()


async def transcribe_file(page: Page, audio: Path, mime: str, *,
                          model_id: str = MODEL_ID,
                          transcript_mode: str = "verbatim",
                          hotwords: str = "",
                          diarize: bool = True, keep: bool = False,
                          title: str | None = None,
                          reauth=None, consent=None) -> UploadResult:
    """Upload one prepared file with retries; ``reauth`` is an async callable
    (usually browser.ensure_auth) invoked when a 401-shaped failure occurs.

    ``model_id`` is the wire id of the selected generation (see
    config.TRANSCRIBE_MODELS); ``transcript_mode`` is verbatim/clean and
    ``hotwords`` the newline-joined keyword list (2.5 only, empty = omitted).

    ``consent`` is an async callable returning True when the user agreed to
    accept the playground biometric notice. It is asked at most once, when
    the 451 biometric gate rejects the upload; on True the acceptance is
    recorded in-page and the upload retried immediately. None/False (or a
    second 451) raises BiometricConsentRequired with guidance text.

    A piece the server reports as speechless is returned as an EMPTY
    UploadResult (``no_speech``) instead of raising: it is a valid answer
    about that piece, and the caller keeps the rest of the run (issue #5).
    """
    title = title or f"mai2srt {time.strftime('%m%d_%H%M%S')}"
    last: Exception | None = None
    asked_consent = False
    for attempt in range(UPLOAD_ATTEMPTS):
        try:
            return await _upload_once(page, audio, mime,
                                      model_id=model_id,
                                      transcript_mode=transcript_mode,
                                      hotwords=hotwords,
                                      diarize=diarize, keep=keep, title=title)
        except TranscribeError as e:
            last = e
            msg = str(e)
            log.warning("attempt %d/%d failed: %s",
                        attempt + 1, UPLOAD_ATTEMPTS, msg[:300])
            # the 451 biometric gate FIRST: it is neither retryable nor a
            # plain fatal 4xx -- the account owes a one-time acceptance,
            # and only the user can give it (it is a legal notice)
            if is_biometric_rejection(msg):
                if consent is not None and not asked_consent:
                    asked_consent = True
                    if await consent():
                        log.info("user accepted the biometric notice; "
                                 "recording it and retrying immediately")
                        await accept_biometric_consent(page)
                        continue
                raise BiometricConsentRequired(
                    "playground 要求当前账号先接受一次生物特征通知"
                    "（音频按生物特征数据处理，BIPA）才能上传：\n"
                    "  CLI: 重新运行并按提示接受，或先执行 mai2srt consent\n"
                    "  桌面端: 设置 → 文件与账号 → 「接受生物特征通知」后重试\n"
                    "(the account must accept the playground biometric "
                    "notice once before audio uploads: run `mai2srt "
                    "consent`, or Settings → accept biometric notice in "
                    "the GUI, then retry)",
                    code="err.consent_required") from e
            # a speechless piece is an EMPTY transcription, not a rejection:
            # retrying cannot turn silence into words, and failing here threw
            # away every piece that would have transcribed fine (issue #5)
            if is_no_speech_rejection(msg):
                log.info("%s contains no speech; treating it as an empty "
                         "transcript (not retrying)", audio.name)
                return UploadResult(rich={}, conversation_id="",
                                    request_id=None,
                                    cleanup_ok=e.cleanup_ok,
                                    no_speech=True)
            # auth failures get their dedicated second chance FIRST --
            # the fatal gate below must never short-circuit a re-login
            if reauth is not None and ("401" in msg or "403" in msg):
                status = await reauth()
                if status == 200:
                    log.info("re-authenticated; retrying immediately")
                    continue
            fatal = _fatal_status_codes(msg)
            if fatal:
                if is_server_stack_rejection(msg):
                    raise TranscribeError(
                        f"server rejected the upload (HTTP 400, server parse "
                        f"overflow), not retrying: {msg[:400]}",
                        code="err.upload_server_limit", status=400) from e
                # deterministic rejection (413 etc.): never succeeds on
                # retry -- fail now instead of re-uploading for minutes
                raise TranscribeError(
                    f"server rejected the upload (HTTP {fatal[0]}), not "
                    f"retrying: {msg[:400]}",
                    code="err.upload_rejected", status=fatal[0]) from e
            if attempt < UPLOAD_ATTEMPTS - 1:
                await asyncio.sleep(RETRY_BACKOFF_S[min(attempt, len(RETRY_BACKOFF_S) - 1)])
    raise TranscribeError(f"all {UPLOAD_ATTEMPTS} attempts failed: {last}",
                          code="err.upload_failed", n=UPLOAD_ATTEMPTS)
