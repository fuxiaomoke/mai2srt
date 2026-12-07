"""mai2srt command line: login / consent / transcribe / process / run.

    mai2srt login
    mai2srt consent             # accept the playground biometric notice once
    mai2srt transcribe <audio> [--out out.mai.json]
                        [--keep-conversation] [--include-raw]
    mai2srt process <x.mai.json> [--out out.srt] [--no-llm] [tuning flags]
    mai2srt run <audio> [--out out.srt] [--json out.mai.json] [--no-llm]
              [tuning flags]

Speaker diarization cannot be disabled: the playground server ignores
{"diarize": false} entirely (live-verified 2026-09-26 -- an empty
transcribeOptions AND an explicit false both came back diarized), so
the old --no-diarize flag was a no-op and has been removed.
"""
from __future__ import annotations

import argparse
import asyncio
import json
import logging
import os
import sys
import tempfile
import time
from pathlib import Path

from . import __version__
from .config import Config, TRANSCRIBE_MODELS, TRANSCRIBE_MODES
from .hotwords import normalize_terms, split_text
from .media.probe import MediaError
from .messages import normalize, tr, user_message
from .runner import (
    build_document,
    finish_srt,
    login_flow,
    run_full,
    transcribe_audio,
)
from .transcribe.client import TranscribeError
from .transcribe.persist import load_mai_json

log = logging.getLogger("mai2srt")


def _setup_logging(cfg: Config, verbose: bool) -> None:
    cfg.ensure_dirs()
    level = logging.DEBUG if verbose else logging.INFO
    fmt = logging.Formatter("%(asctime)s %(levelname)-7s %(name)s | %(message)s",
                            "%H:%M:%S")
    root = logging.getLogger("mai2srt")
    root.setLevel(level)
    root.handlers.clear()
    con = logging.StreamHandler(sys.stderr)
    con.setFormatter(fmt)
    root.addHandler(con)
    fh = logging.FileHandler(cfg.log_dir / "mai2srt.log", encoding="utf-8")
    fh.setFormatter(fmt)
    root.addHandler(fh)


async def cmd_login(cfg: Config, account: str | None = None) -> int:
    if account:
        from .config import add_account, set_active_account
        name = account.strip()
        try:
            add_account(cfg, name)
        except ValueError:
            pass  # already registered (or default): just (re)sign in
        set_active_account(cfg, name)
        log.info("signing in account '%s'", name)
    try:
        await login_flow(cfg, on_log=log.info, consent=_consent_prompt)
    except TranscribeError as e:
        log.error("%s", e)
        return 1
    log.info("signed in; session persisted under %s", cfg.data_dir)
    return 0


def _resolve_keep(cfg: Config, args: argparse.Namespace) -> bool:
    """--keep-conversation overrides the app-config toggle; when the flag is
    absent the toggle (default ON = delete) decides, so CLI and GUI agree."""
    if args.keep_conversation:
        return True
    from .config import auto_delete_conversation
    return not auto_delete_conversation(cfg)


def _hotwords_from_args(args: argparse.Namespace) -> list[str] | None:
    """--hotwords / --hotwords-file -> normalized terms; None = stored list."""
    chunks: list[str] = []
    if getattr(args, "hotwords", None):
        chunks.append(args.hotwords)
    path = getattr(args, "hotwords_file", None)
    if path:
        try:
            chunks.append(Path(path).read_text(encoding="utf-8"))
        except OSError as e:
            raise TranscribeError(f"cannot read hotwords file {path}: {e}",
                                  code="err.input_missing", path=path) from e
    if not chunks:
        return None
    return normalize_terms(t for chunk in chunks for t in split_text(chunk))


#: config.validation error codes -> the translated one-liner the CLI shows
_TRANSCRIBE_ERROR_KEYS = {
    "too_many": "err.hotwords_too_many",
    "too_long": "err.hotwords_too_long",
    "too_big": "err.hotwords_too_big",
    "unknown_model": "err.unknown_model",
    "unknown_mode": "err.unknown_mode",
}


def _transcribe_error(cfg: Config, exc: ValueError) -> str:
    key = _TRANSCRIBE_ERROR_KEYS.get(str(exc))
    return tr(cfg.lang, key) if key else str(exc)


async def _consent_prompt() -> bool:
    """Terminal Y/N when the 451 biometric gate rejects an upload.

    A legal notice is accepted only by an explicit user action: the CLI
    asks (the website shows the same dialog) instead of silently POSTing
    the acceptance. Non-interactive stdin (pipes/scripts) declines, so
    the run ends with the `mai2srt consent` guidance instead of hanging.
    """
    if not sys.stdin.isatty():
        return False
    print("\nplayground 要求当前账号先接受一次生物特征通知（音频按生物特征数据"
          "处理，BIPA）后才能上传：\n"
          "接受后记录保存在账号上，仅此一次。是否现在接受？ [y/N] ",
          end="", flush=True)
    answer = await asyncio.to_thread(input)
    return answer.strip().lower() in ("y", "yes")


async def cmd_consent(cfg: Config) -> int:
    from .runner import consent_flow
    try:
        await consent_flow(cfg, on_log=log.info)
    except TranscribeError as e:
        log.error("%s", user_message(e, cfg.lang))
        log.debug("consent failed: %s", e)
        return 1
    return 0


async def cmd_transcribe(cfg: Config, args: argparse.Namespace) -> int:
    audio = Path(args.audio)
    doc, stitched, silent = await transcribe_audio(
        cfg, audio,
        keep=_resolve_keep(cfg, args),
        include_raw=args.include_raw,
        model=args.model, mode=args.mode,
        hotwords=_hotwords_from_args(args),
        on_log=log.info,
        on_consent=_consent_prompt)
    if silent:
        log.warning("%d chunk(s) contained no speech and were skipped: %s",
                    len(silent), ", ".join(str(n) for n in silent))
    out_path = Path(args.out) if args.out else audio.with_suffix(".mai.json")
    if args.keep_old and out_path.exists():
        from .storage import archive_beside
        archived = archive_beside(out_path)
        if archived:
            log.info("archived previous result: %s", archived)
    _write_doc(out_path, doc)
    log.info("wrote %s  (%d words, %d utterances, %.1fs)",
             out_path, len(stitched.transcript.words),
             len(stitched.transcript.utterances), stitched.audio_duration_s)
    return 0


def _write_doc(out_path: Path, doc: dict) -> None:
    out_path.write_text(
        json.dumps(doc, ensure_ascii=False, indent=1), encoding="utf-8")


# ---------------------------------------------------------------------------
# segmentation + post-processing (M2/M3) -- thin wrappers over runner
# ---------------------------------------------------------------------------

def _tuned_params(args: argparse.Namespace) -> tuple:
    from .segment import SegmentParams
    from .postprocess import PostprocessParams
    sp = SegmentParams(
        max_duration_s=args.max_duration,
        max_chars=args.max_chars,
        min_duration_s=args.min_duration,
        min_chars=args.min_chars,
        split_pause_s=args.split_pause,
    )
    pp = PostprocessParams(
        max_duration_s=args.max_duration,
        max_chars=args.max_chars,
        min_duration_s=args.min_duration,
        merge_gap_threshold_s=args.merge_gap,
        dialogue_gap_tolerance_s=args.tolerance,
        mai_expand_s=args.expand,
    )
    return sp, pp


def cmd_process(cfg: Config, args: argparse.Namespace) -> int:
    src = Path(args.mai_json)
    if not src.exists():
        log.error("%s", user_message(
            TranscribeError(f"input not found: {src}", code="err.input_missing",
                            path=src), cfg.lang))
        return 1
    try:
        t = load_mai_json(src)
    except (ValueError, OSError) as e:
        raise TranscribeError(f"cannot read {src}: {e}",
                              code="err.bad_json", path=src) from e
    if not t.words:
        log.error("no words in %s; re-transcribe the source audio", src)
        return 1
    log.info("loaded %s: %d words, %.1fs", src.name, len(t.words), t.duration_s)
    sp, pp = _tuned_params(args)
    srt, n_entries, n_dial = finish_srt(
        cfg, t, t.duration_s, segment_params=sp, post_params=pp,
        use_llm=not args.no_llm, on_log=log.info)

    out = Path(args.out) if args.out else src.with_suffix(".srt")
    out.write_text(srt, encoding="utf-8")
    log.info("wrote %s  (%d entries, %d dialogue)", out, n_entries, n_dial)
    return 0


async def cmd_run(cfg: Config, args: argparse.Namespace) -> int:
    audio = Path(args.audio)
    sp, pp = _tuned_params(args)
    res = await run_full(
        cfg, audio,
        keep=_resolve_keep(cfg, args),
        include_raw=args.include_raw,
        model=args.model, mode=args.mode,
        hotwords=_hotwords_from_args(args),
        archive_existing=args.keep_old,
        segment_params=sp, post_params=pp,
        use_llm=not args.no_llm,
        on_log=log.info,
        on_consent=_consent_prompt)
    log.info("done: %d words -> %d entries (%d dialogue)",
             res.words, res.entries, res.dialogue)
    return 0


def cmd_serve(cfg: Config, args: argparse.Namespace) -> int:
    import uvicorn
    from .server.app import create_app
    uvicorn.run(create_app(cfg), host="127.0.0.1", port=args.port,
                log_level="info")
    return 0


def _add_transcribe(sp: argparse.ArgumentParser) -> None:
    sp.add_argument("--model", choices=tuple(TRANSCRIBE_MODELS), default=None,
                    help="playground generation (default: stored setting, 2.5)")
    sp.add_argument("--mode", choices=TRANSCRIBE_MODES, default=None,
                    help="transcript style (default: stored setting, verbatim)")
    sp.add_argument("--hotwords", default=None,
                    help="keyword terms, separated by comma, Chinese comma or "
                         "newline (MAI-Transcribe-2.5 only)")
    sp.add_argument("--hotwords-file", default=None,
                    help="read keyword terms from a UTF-8 text file (2.5 only)")
    sp.add_argument("--keep-old", action="store_true",
                    help="archive an existing .mai.json as "
                         "<name>_YYYYMMDDHHMMSS.mai.json before overwriting "
                         "(default: overwrite)")


def _add_tuning(sp: argparse.ArgumentParser) -> None:
    sp.add_argument("--max-duration", type=float, default=12.0,
                    help="max line duration s (default 12)")
    sp.add_argument("--max-chars", type=int, default=60,
                    help="max line chars (default 60)")
    sp.add_argument("--min-duration", type=float, default=1.2,
                    help="min line duration s (default 1.2)")
    sp.add_argument("--min-chars", type=int, default=5,
                    help="min line chars, 0 disables (default 5)")
    sp.add_argument("--split-pause", type=float, default=0.8,
                    help="inter-word pause s that marks a split candidate (default 0.8)")
    sp.add_argument("--merge-gap", type=float, default=0.8,
                    help="max gap s the smart merge may bridge (default 0.8)")
    sp.add_argument("--tolerance", type=float, default=0.2,
                    help="dialogue adjacency tolerance s: how soon after a line "
                         "ends the next may start and still count as the same "
                         "exchange (MAI X-Y-X interleave) (default 0.2)")
    sp.add_argument("--expand", type=float, default=0.25,
                    help="timestamp outward expansion s (default 0.25)")


def main(argv: list[str] | None = None) -> int:
    for stream in (sys.stderr, sys.stdout):
        try:
            stream.reconfigure(encoding="utf-8", errors="replace")
        except Exception:  # noqa: BLE001
            pass

    ap = argparse.ArgumentParser(
        prog="mai2srt",
        description="playground.microsoft.ai MAI-Transcribe transcription "
                    "-> word-timestamp JSON -> segmented/dialogue SRT")
    ap.add_argument("--version", action="version", version=__version__)
    ap.add_argument("-v", "--verbose", action="store_true")
    #: language of the progress lines on stdout (the GUI sends its own per
    #: job). The technical detail log stays English either way.
    ap.add_argument("--lang", choices=("zh", "en"), default=None,
                    help="language of the progress output (default: $MAI2SRT_LANG or zh)")
    sub = ap.add_subparsers(dest="cmd", required=True)

    lp = sub.add_parser("login", help="open a browser and (re)establish the session")
    lp.add_argument("--account", default=None,
                    help="sign into this named account (created if new); "
                         "each account keeps its own cookies + browser profile")

    cp = sub.add_parser(
        "consent", help="accept the playground biometric notice once "
                        "(unblocks audio uploads rejected with HTTP 451)")

    tp = sub.add_parser("transcribe", help="audio -> <name>.mai.json")
    tp.add_argument("audio")
    tp.add_argument("--out", default=None, help="output json path")
    tp.add_argument("--keep-conversation", action="store_true", default=None,
                    help="keep the playground conversation (overrides the "
                         "app config toggle; default = config value)")
    tp.add_argument("--include-raw", action="store_true",
                    help="embed raw rich_transcription payloads")
    _add_transcribe(tp)

    pp = sub.add_parser("process", help="<name>.mai.json -> SRT (offline)")
    pp.add_argument("mai_json")
    pp.add_argument("--out", default=None, help="output srt path")
    pp.add_argument("--no-llm", action="store_true",
                    help="skip LLM split-point selection (deterministic only)")
    _add_tuning(pp)

    rp = sub.add_parser("run", help="audio -> transcribe + segment + SRT")
    rp.add_argument("audio")
    rp.add_argument("--out", default=None, help="output srt path")
    rp.add_argument("--json", default=None, help="output json path "
                    "(default <name>.mai.json next to the audio)")
    rp.add_argument("--keep-conversation", action="store_true", default=None)
    rp.add_argument("--include-raw", action="store_true")
    rp.add_argument("--no-llm", action="store_true",
                    help="skip LLM split-point selection (deterministic only)")
    _add_transcribe(rp)
    _add_tuning(rp)

    sv = sub.add_parser("serve", help="run the UI backend API server")
    sv.add_argument("--port", type=int, default=47613)

    args = ap.parse_args(argv)
    cfg = Config(lang=normalize(args.lang or os.environ.get("MAI2SRT_LANG")))
    _setup_logging(cfg, args.verbose)

    if args.cmd == "login":
        return asyncio.run(cmd_login(cfg, account=args.account))
    if args.cmd == "consent":
        return asyncio.run(cmd_consent(cfg))
    if args.cmd == "transcribe":
        try:
            return asyncio.run(cmd_transcribe(cfg, args))
        except ValueError as e:
            log.error("%s", _transcribe_error(cfg, e))
            return 1
        except (TranscribeError, MediaError) as e:
            # the console gets the same human sentence the GUI shows; -v
            # additionally prints the technical message via the log below
            log.error("%s", user_message(e, cfg.lang))
            log.debug("transcription failed: %s", e)
            return 1
    if args.cmd == "process":
        try:
            return cmd_process(cfg, args)
        except (TranscribeError, MediaError) as e:
            log.error("%s", user_message(e, cfg.lang))
            log.debug("process failed: %s", e)
            return 1
    if args.cmd == "run":
        try:
            return asyncio.run(cmd_run(cfg, args))
        except ValueError as e:
            log.error("%s", _transcribe_error(cfg, e))
            return 1
        except (TranscribeError, MediaError) as e:
            log.error("%s", user_message(e, cfg.lang))
            log.debug("run failed: %s", e)
            return 1
    if args.cmd == "serve":
        return cmd_serve(cfg, args)
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
