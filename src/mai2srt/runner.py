"""Shared run pipeline used by both the CLI and the UI server.

Everything here is callback-driven (``on_stage`` / ``on_log``) so the CLI can
wire it to logging while the server bridges the same callbacks to SSE events.
"""
from __future__ import annotations

import asyncio
import json
import logging
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable

from .config import (
    Config, MODEL_ID, load_app_config, llm_config_from, resolve_transcribe,
    transcribe_model_id, TRANSCRIBE_MODELS,
)
from .hotwords import serialize as serialize_hotwords
from .media.chunk import prepare
from .messages import tr
from .media.probe import MediaError, probe
from .postprocess import PostprocessParams, process as postprocess
from .segment import SegmentParams, segment_transcript
from .segment.llm import OpenAICompatibleSplitter
from .srt import to_srt
from .transcribe import browser
from .transcribe.client import (
    BiometricConsentRequired, TranscribeError, transcribe_file,
)
from .transcribe.parser import has_word_timestamps, parse_rich
from .transcribe.stitch import stitch

log = logging.getLogger("mai2srt")

#: stage names surfaced through on_stage (UI timeline + SSE)
STAGES = ("prepare", "upload", "transcribe", "segment", "postprocess")


@dataclass
class RunResult:
    doc: dict                 # mai.json document
    srt: str                  # final subtitles
    json_path: Path
    srt_path: Path
    words: int
    entries: int
    dialogue: int
    # M6d refine hand-off: the actual SubEntry list + the sorted word refs it
    # indexes into, so the server can persist the transcription-time
    # segmentation as an origin=llm edit record without re-deriving it
    entry_list: list | None = None
    word_refs: list | None = None
    #: None = the LLM was not requested or did its job; otherwise the reason
    #: some or all over-limit runs fell back to the deterministic split (see
    #: build_entries). Surfaced to the UI so a silent quality loss is visible.
    llm_note: str | None = None
    #: 1-based numbers of the pieces the server reported as speechless and
    #: that were therefore skipped (issue #5). Empty = every piece had speech.
    #: Surfaced so the UI can explain the missing stretch instead of leaving
    #: the user wondering why nothing came out of it.
    silent_chunks: list[int] = field(default_factory=list)


StageCb = Callable[[str, str], None]     # (stage, detail)
LogCb = Callable[[str], None]
#: async () -> bool, asked when the 451 biometric gate rejects an upload;
#: True = the user agreed to accept the playground biometric notice
ConsentCb = Callable[[], object]


def _noop_stage(stage: str, detail: str) -> None:
    pass


def _default_log(msg: str) -> None:
    log.info("%s", msg)


async def _upload_pieces(page, pieces, *, audio: Path,
                         model_id: str = MODEL_ID,
                         transcript_mode: str = "verbatim",
                         hotwords: str = "",
                         diarize: bool,
                         keep: bool, on_stage: StageCb, on_log: LogCb,
                         reauth=None, on_consent=None, lang: str = "zh",
                         ) -> tuple[list, list, list[int]]:
    """Upload every prepared piece; returns (parts, raws, silent 1-based no.s).

    A piece the server reports as speechless is NOT a failure (issue #5): it
    contributes an empty transcript so its offset stays in the timeline, the
    run continues with the remaining pieces, and its number is returned so the
    caller can tell the user which stretch was skipped. Any OTHER empty
    transcription still aborts -- that is a protocol regression, not silence.
    """
    parts: list = []
    raws: list = []
    silent: list[int] = []
    for i, (upath, offset) in enumerate(pieces):
        on_stage("upload", "chunk %d/%d" % (i + 1, len(pieces)))
        try:
            res = await transcribe_file(
                page, upath, _mime(upath),
                model_id=model_id,
                transcript_mode=transcript_mode,
                hotwords=hotwords,
                diarize=diarize,
                keep=keep,
                title="mai2srt %s %s" % (audio.stem[:30],
                                         time.strftime("%m%d_%H%M")),
                reauth=reauth,
                consent=on_consent,
            )
        except BiometricConsentRequired:
            # the GUI has no prompt here (on_consent is None): the
            # error text itself carries the settings-page guidance;
            # the log line below makes it visible in the job log too
            on_log(tr(lang, "run.consent_needed"))
            raise
        raws.append(res.rich)
        if res.cleanup_ok is False:
            # "leave no trace" failed: the promise is user-facing, so
            # the failure must be too (file-log-only is not enough)
            on_log(tr(lang, "run.cleanup_failed"))
        on_stage("transcribe", "chunk %d" % (i + 1))
        t = parse_rich(res.rich)
        if res.no_speech:
            silent.append(i + 1)
            on_log(tr(lang, "run.chunk_silent", i=i + 1, n=len(pieces)))
        elif not has_word_timestamps(t):
            on_log(tr(lang, "run.chunk_no_words", i=i))
            raise TranscribeError(f"chunk {i}: no word timestamps",
                                  code="err.no_timestamps", i=i)
        parts.append((t, offset, upath.name))
        if not res.no_speech:
            on_log(tr(lang, "run.chunk_done", i=i + 1, n=len(pieces),
                      utts=len(t.utterances), words=len(t.words)))
    return parts, raws, silent


def _write_text(path: Path, text: str) -> None:
    """Write an artifact, turning an unwritable target into a readable error.

    A locked or read-only output (OneDrive sync, a protected folder) is a
    normal user mistake, and "[Errno 13] Permission denied" in the error box
    does not say which file. The technical message still travels as the
    exception's own text, for the log."""
    try:
        path.write_text(text, encoding="utf-8")
    except OSError as e:
        raise TranscribeError(f"cannot write {path}: {e}",
                              code="err.file_write", path=path) from e


def _require_speech(stitched, on_log: LogCb, lang: str = "zh") -> None:
    """Fail loudly when the whole file was speechless.

    Every piece came back "no speech": there is no subtitle to produce. Writing
    an empty .srt (or a 0-word .mai.json) would look like a success while
    delivering nothing, so name the real situation instead (issue #5).

    prepare() catches the no-signal case before uploading anything; this is the
    backstop for material that only the server could judge (music, say).
    """
    if stitched.transcript.words:
        return
    msg = tr(lang, "run.no_speech")
    on_log(msg)
    raise TranscribeError(msg)


async def transcribe_audio(
    cfg: Config,
    audio: Path,
    diarize: bool = True,
    keep: bool = False,
    include_raw: bool = False,
    model: str | None = None,
    mode: str | None = None,
    hotwords: list[str] | None = None,
    on_stage: StageCb = _noop_stage,
    on_log: LogCb = _default_log,
    on_consent: ConsentCb | None = None,
) -> tuple[dict, object, list[int]]:
    """Probe -> prepare -> upload per chunk -> stitch.

    ``model`` / ``mode`` / ``hotwords`` override the stored transcription
    options for this run; None means "use the stored value" (see
    config.resolve_transcribe). Returns (doc, stitched, silent_chunks).
    """
    lang = cfg.lang
    opts = resolve_transcribe(cfg, model=model, mode=mode, hotwords=hotwords)
    if not TRANSCRIBE_MODELS[opts["model"]]["hotwords"] and opts["hotwords"]:
        # the legacy generation has no keyword channel (supportsContext is
        # unset server-side); say so instead of silently sending a dead field
        on_log(tr(lang, "run.hotwords_ignored"))
        opts["hotwords"] = []
    model_id = transcribe_model_id(opts["model"])
    terms = serialize_hotwords(opts["hotwords"])
    if not audio.exists():
        raise TranscribeError(f"audio not found: {audio}",
                              code="err.audio_missing", path=audio)
    on_stage("prepare", audio.name)
    # ffprobe/ffmpeg are blocking subprocesses: offloading keeps the server
    # event loop alive so SSE progress reaches the UI DURING preparation
    info = await asyncio.to_thread(probe, audio)
    on_log(tr(lang, "run.source", name=audio.name, dur=info.duration_s,
              ch=info.channels, codec=info.codec,
              size=info.size_bytes / 1024 / 1024))
    on_log(tr(lang, "run.transcribe_opts",
              model=TRANSCRIBE_MODELS[opts["model"]]["label"],
              mode=opts["mode"], n=len(opts["hotwords"])))

    import tempfile
    workdir = Path(tempfile.mkdtemp(prefix="mai2srt_", dir=str(cfg.data_dir)))
    try:
        # prepare()'s ffmpeg calls block for minutes on long video; both
        # callbacks are thread-safe (server jobs emit marshals onto the
        # loop, CLI logging is thread-safe), so progress can flow from the
        # to_thread worker directly -- without it the UI sat on a static
        # "prepare" stage and looked wedged (2026-10-13)
        def _prep_progress(msg: str) -> None:
            on_log(msg)
            on_stage("prepare", msg)
        pieces = await asyncio.to_thread(prepare, audio, info, workdir,
                                         _prep_progress, lang)
        on_log(tr(lang, "run.upload_plan", n=len(pieces)))
    except MediaError as e:
        on_log(tr(lang, "run.prep_failed", err=e))
        raise

    parts: list = []
    raws: list = []
    silent: list[int] = []
    try:
        from playwright.async_api import async_playwright
        async with async_playwright() as p:
            # headless: transcription must never pop a browser window at the
            # user; auth leans on the cookie jar + silent SSO only
            ctx = await browser.launch(p, cfg, headless=True)
            page = await browser.open_page(ctx)
            status = await browser.ensure_auth(page, cfg, interactive=False)
            if status != 200:
                on_log(tr(lang, "run.not_signed_in"))
                raise TranscribeError("not signed in",
                                  code="err.not_signed_in")
            try:
                parts, raws, silent = await _upload_pieces(
                    page, pieces, audio=audio,
                    model_id=model_id, transcript_mode=opts["mode"],
                    hotwords=terms, diarize=diarize, keep=keep,
                    on_stage=on_stage, on_log=on_log,
                    reauth=lambda: browser.ensure_auth(
                        page, cfg, interactive=False),
                    on_consent=on_consent, lang=lang)
            finally:
                try:
                    await ctx.close()
                except Exception:  # noqa: BLE001
                    pass
    finally:
        import shutil
        await asyncio.to_thread(shutil.rmtree, workdir, ignore_errors=True)

    stitched = stitch(parts, info.duration_s)
    _require_speech(stitched, on_log, lang)
    doc = build_document(audio, stitched, raws, include_raw, opts)
    return doc, stitched, silent


def build_document(source: Path, stitched, raws: list, include_raw: bool,
                   opts: dict | None = None) -> dict:
    """Serialize a stitched transcript into the .mai.json document shape.

    ``opts`` records HOW the transcript was produced (generation, transcript
    style, number of keyword terms). Without it two runs of the same audio
    are indistinguishable after the fact -- the engine string alone no longer
    names a generation, and the model is a per-run choice now.
    """
    t = stitched.transcript
    opts = opts or {}
    model_key = opts.get("model") or "2.5"
    doc = {
        "text": t.text(),
        "language": t.language,
        "duration": stitched.audio_duration_s,
        "engine": "playground_mai-transcribe",
        "model": transcribe_model_id(model_key),
        "transcribe_mode": opts.get("mode") or "verbatim",
        "hotwords_count": len(opts.get("hotwords") or []),
        "source": str(source),
        "generated_at": time.strftime("%Y-%m-%d %H:%M:%S"),
        "chunks": [
            {"file": c.file, "offset_s": round(c.offset_s, 3),
             "duration_s": round(c.duration_s, 3),
             "utterances": c.utterances, "words": c.words}
            for c in stitched.chunks
        ],
        "utterances": [
            {"speaker": u.speaker, "start": round(u.start, 3),
             "end": round(u.end, 3), "text": u.text, "language": u.language}
            for u in t.utterances
        ],
        "words": [
            {"text": w.text, "start": round(w.start, 3),
             "end": round(w.end, 3), "speaker": w.speaker}
            for w in t.words
        ],
    }
    if include_raw:
        doc["raw_responses"] = raws
    return doc


def _mime(path: Path) -> str:
    ext = path.suffix.lstrip(".").lower()
    if ext == "mp3":
        return "audio/mpeg"
    if ext == "wav":
        return "audio/wav"
    raise MediaError(f"prepared file has unexpected extension: {path.name}",
                         code="err.bad_prepared_file", name=path.name)


def build_entries(
    cfg: Config,
    transcript,
    audio_duration_s: float,
    segment_params: SegmentParams | None = None,
    post_params: PostprocessParams | None = None,
    use_llm: bool = True,
    on_stage: StageCb = _noop_stage,
    on_log: LogCb = _default_log,
) -> tuple[list, str | None]:
    """Segment + post-process -> (SubEntry list, llm_note).

    The refine workspace needs the entries themselves (each carries its word
    list, so manual merge/split/text edits can recompute timestamps); the SRT
    text is only the final serialization of that structure.

    ``llm_note`` is None when the LLM was not requested or worked; the string
    "unavailable" when no endpoint is configured; otherwise the splitter's
    failure message (results then came from the deterministic fallback).
    """
    sp = segment_params or SegmentParams()
    pp = post_params or PostprocessParams(
        max_duration_s=sp.max_duration_s, max_chars=sp.max_chars,
        min_duration_s=sp.min_duration_s,
    )
    splitter = None
    if use_llm:
        splitter = _make_splitter(cfg, on_log)
    on_stage("segment", "")
    llm_err: list[str] = []
    segs = segment_transcript(transcript, sp, splitter=splitter, log=on_log,
                              llm_status=llm_err, lang=cfg.lang)
    on_log(tr(cfg.lang, "run.segmented", n=len(segs)))
    on_stage("postprocess", "")
    entries = postprocess(segs, pp, audio_duration_s=audio_duration_s,
                          split_params=sp, log=on_log, lang=cfg.lang)
    dial = sum(1 for e in entries if e.is_dialogue)
    on_log(tr(cfg.lang, "run.postprocessed", n=len(entries), dialogue=dial))
    llm_note: str | None = None
    if use_llm:
        if splitter is None:
            llm_note = "unavailable"
        elif llm_err:
            llm_note = llm_err[0]
    return entries, llm_note


def finish_srt(
    cfg: Config,
    transcript,
    audio_duration_s: float,
    segment_params: SegmentParams | None = None,
    post_params: PostprocessParams | None = None,
    use_llm: bool = True,
    on_stage: StageCb = _noop_stage,
    on_log: LogCb = _default_log,
) -> tuple[str, int, int]:
    """Segment + post-process -> (srt_text, entry_count, dialogue_count)."""
    entries, _llm_note = build_entries(
        cfg, transcript, audio_duration_s,
        segment_params=segment_params, post_params=post_params,
        use_llm=use_llm, on_stage=on_stage, on_log=on_log)
    dial = sum(1 for e in entries if e.is_dialogue)
    return to_srt(entries), len(entries), dial


def _make_splitter(cfg: Config, on_log: LogCb = _default_log):
    """Active-endpoint splitter: llm_active (multi-provider) > legacy llm."""
    from .segment.llm import ProtocolSplitter, resolve_endpoint
    app_config = load_app_config(cfg)
    endpoint = resolve_endpoint(app_config)
    if not endpoint.api_key or not endpoint.model:
        on_log(tr(cfg.lang, "run.llm_missing"))
        return None
    on_log(tr(cfg.lang, "run.llm_active", model=endpoint.model,
              url=endpoint.base_url, proto=endpoint.protocol,
              effort=endpoint.effort or "n/a"))
    return ProtocolSplitter(endpoint, log=on_log)


async def run_full(
    cfg: Config,
    audio: Path,
    json_path: Path | None = None,
    diarize: bool = True,
    keep: bool = False,
    include_raw: bool = False,
    model: str | None = None,
    mode: str | None = None,
    hotwords: list[str] | None = None,
    archive_existing: bool = False,
    segment_params: SegmentParams | None = None,
    post_params: PostprocessParams | None = None,
    use_llm: bool = True,
    on_stage: StageCb = _noop_stage,
    on_log: LogCb = _default_log,
    on_consent: ConsentCb | None = None,
) -> RunResult:
    """transcribe + segment + postprocess in one shot; writes both artifacts.

    json_path: where the .mai.json goes (None = next to the audio, the CLI
    default; the GUI passes the storage-library path). The .srt ALWAYS
    lands next to the audio -- subtitles follow the media, transcripts
    follow the storage policy."""
    doc, stitched, silent_chunks = await transcribe_audio(
        cfg, audio, diarize=diarize, keep=keep, include_raw=include_raw,
        model=model, mode=mode, hotwords=hotwords,
        on_stage=on_stage, on_log=on_log, on_consent=on_consent)
    json_path = json_path or audio.with_suffix(".mai.json")
    json_path.parent.mkdir(parents=True, exist_ok=True)
    if archive_existing:
        # copy the previous result (and its edit record) to a timestamped
        # sibling right before the overwrite: a failed run above leaves the
        # old project untouched, and the archived copy stays a normal project
        from .storage import archive_beside
        archived = archive_beside(json_path)
        if archived:
            on_log(tr(cfg.lang, "run.archived_old", path=archived))
    _write_text(json_path, json.dumps(doc, ensure_ascii=False, indent=1))
    on_log(tr(cfg.lang, "run.wrote_json", path=json_path,
              words=len(stitched.transcript.words)))

    # segmentation + LLM split-point calls are blocking (sync HTTP): offload.
    # build_entries (not finish_srt) so the entry structure survives for the
    # refine hand-off edit record
    entries, llm_note = await asyncio.to_thread(
        build_entries, cfg, stitched.transcript, stitched.audio_duration_s,
        segment_params, post_params, use_llm, on_stage, on_log)
    n_dial = sum(1 for e in entries if e.is_dialogue)
    srt = to_srt(entries)
    srt_path = audio.parent / (audio.stem + ".srt")
    _write_text(srt_path, srt)
    on_log(tr(cfg.lang, "run.wrote_srt", path=srt_path))
    if llm_note:
        on_log(tr(cfg.lang, "run.llm_degraded", err=llm_note))
    return RunResult(
        doc=doc, srt=srt, json_path=json_path, srt_path=srt_path,
        words=len(stitched.transcript.words),
        entries=len(entries), dialogue=n_dial,
        entry_list=entries,
        word_refs=sorted(stitched.transcript.words, key=lambda w: w.start),
        llm_note=llm_note, silent_chunks=silent_chunks)


async def consent_flow(cfg: Config, on_log: LogCb = _default_log) -> dict:
    """Accept the playground biometric notice once for the active account.

    Same POST the site's own consent dialog makes (issue #1: audio counts
    as biometric data under BIPA, and a headless client never sees the
    dialog -- uploads hard-fail with 451 until the account has accepted).
    The acceptance is stored server-side, so it survives this session.
    Idempotent: reports "already accepted" when the account needs nothing.
    """
    from playwright.async_api import async_playwright
    from .transcribe.client import (
        CONSENT_KIND, accept_biometric_consent, consent_status,
    )
    async with async_playwright() as p:
        ctx = await browser.launch(p, cfg, headless=True)
        try:
            page = await browser.open_page(ctx)
            status = await browser.ensure_auth(page, cfg, interactive=False)
            if status != 200:
                on_log(tr(cfg.lang, "run.not_signed_in"))
                raise TranscribeError("not signed in",
                                  code="err.not_signed_in")
            st = await consent_status(page, CONSENT_KIND)
            if not st.get("needed"):
                on_log(tr(cfg.lang, "consent.no_need"))
                return {"accepted": False, "needed": False, "status": st}
            on_log(tr(cfg.lang, "consent.required",
                      jurisdiction=st.get("jurisdiction", "?")))
            res = await accept_biometric_consent(page, CONSENT_KIND)
            on_log(tr(cfg.lang, "consent.accepted"))
            return {"accepted": True, "needed": True, "status": res}
        finally:
            try:
                await ctx.close()
            except Exception:  # noqa: BLE001
                pass


async def login_flow(cfg: Config, on_log: LogCb = _default_log,
                     consent: ConsentCb | None = None) -> dict:
    """Interactive browser sign-in; returns {"status", "consent_needed",
    "consent_accepted"}.

    The visible browser opens DIRECTLY on the Microsoft account picker --
    no playground chat page flash before the login UI. Raises when the
    sign-in does not complete (window closed / timeout) so the UI job
    ends in an error state instead of a false success.

    A fresh account always owes the playground biometric notice (issue
    #1) and the user is right here with a live session: the still-open
    login page checks the notice (one GET, no side effects) and, when
    ``consent`` returns True, accepts it NOW -- instead of letting the
    first transcription discover the 451. Non-interactive callers pass
    consent=None and surface "consent_needed" themselves.
    """
    from playwright.async_api import async_playwright
    async with async_playwright() as p:
        ctx = await browser.launch(p, cfg, headless=False)
        page = await browser.open_page(ctx, url=browser.login_url("select_account"))
        status = await browser.wait_for_login(page, cfg)
        consent_needed = False
        consent_accepted = False
        if status == 200:
            try:
                from .transcribe.client import (
                    CONSENT_KIND, accept_biometric_consent, consent_status,
                )
                st = await consent_status(page, CONSENT_KIND)
                consent_needed = bool(st.get("needed"))
                if consent_needed:
                    on_log(tr(cfg.lang, "login.consent_needed"))
                    if consent is not None and await consent():
                        await accept_biometric_consent(page, CONSENT_KIND)
                        consent_accepted = True
                        consent_needed = False
                        on_log(tr(cfg.lang, "login.consent_accepted"))
                    elif consent is None:
                        on_log(tr(cfg.lang, "login.consent_hint"))
                else:
                    on_log(tr(cfg.lang, "consent.no_need"))
            except TranscribeError as e:
                # the login itself succeeded; a consent hiccup must never
                # turn that into a failed job
                on_log(tr(cfg.lang, "login.consent_check_failed", err=e))
        try:
            await ctx.close()
        except Exception:  # noqa: BLE001
            pass
    on_log(tr(cfg.lang, "run.auth_status", status=status))
    if status != 200:
        raise TranscribeError(
            "登录未完成：浏览器窗口被关闭或等待超时 (sign-in not completed)",
            code="err.login_incomplete")
    return {"status": status, "consent_needed": consent_needed,
            "consent_accepted": consent_accepted}
