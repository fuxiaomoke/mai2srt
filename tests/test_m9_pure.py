"""M9 pure tests: transcription options (2.5/2, verbatim/clean, keywords).

Also pins two behaviours the 2.5 work uncovered:
- the X-Y-Z-X dialogue seed must require three DISTINCT speakers (an ordinary
  A B B A alternation was merged into one dialogue line);
- 2.5 emits punctuation as zero-duration words, which the whole pipeline must
  keep passing through without producing zero-length subtitle lines.
"""
from __future__ import annotations

import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from mai2srt.config import (  # noqa: E402
    DEFAULT_TRANSCRIBE_MODE, DEFAULT_TRANSCRIBE_MODEL, Config,
    resolve_transcribe, set_transcribe_settings, transcribe_model_id,
    transcribe_settings, TRANSCRIBE_MODELS,
)
from mai2srt.hotwords import (  # noqa: E402
    HOTWORDS_MAX_CHARS, HOTWORDS_MAX_TERM_CHARS, HOTWORDS_MAX_TERMS,
    first_problem, normalize_terms, serialize, split_text,
)
from mai2srt.postprocess import PostprocessParams, SubEntry, process  # noqa: E402
from mai2srt.postprocess.dialogue import detect_dialogue  # noqa: E402
from mai2srt.runner import build_document  # noqa: E402
from mai2srt.segment import SegmentParams, segment_transcript  # noqa: E402
from mai2srt.transcribe.client import (  # noqa: E402
    _add_body, _create_body, _stream_body,
)
from mai2srt.transcribe.parser import (  # noqa: E402
    Transcript, Utterance, Word, parse_rich,
)
from mai2srt.transcribe.stitch import StitchedTranscript  # noqa: E402


# ------------------------------------------------------------------ keywords

def test_split_accepts_ascii_and_chinese_comma_and_newlines():
    assert split_text("杰克,MAI， 术语\n产品") == ["杰克", "MAI", "术语", "产品"]
    assert split_text("  ,\n,， ") == []
    assert split_text(None) == []


def test_normalize_dedupes_case_insensitively_and_keeps_first_spelling():
    assert normalize_terms(["MAI", "mai", " 杰克 ", "", None, "杰克"]) == \
        ["MAI", "杰克"]
    # order is the user's, never sorted
    assert normalize_terms(["b", "a"]) == ["b", "a"]


def test_serialize_is_one_term_per_line():
    assert serialize(["a", "b"]) == "a\nb"
    assert serialize([]) == ""


def test_caps_match_the_playground_client():
    assert HOTWORDS_MAX_TERMS == 1000
    assert HOTWORDS_MAX_TERM_CHARS == 50
    assert HOTWORDS_MAX_CHARS == 8000
    assert first_problem(["ok"] * 10) is None
    too_many = ["t%d" % i for i in range(HOTWORDS_MAX_TERMS + 1)]
    assert first_problem(too_many) == "too_many"
    assert first_problem(["x" * (HOTWORDS_MAX_TERM_CHARS + 1)]) == "too_long"
    # 200 distinct 40-char terms: under the per-term cap, over the total cap
    assert first_problem([("y" * 38) + ("%02d" % i) for i in range(200)]) == \
        "too_big"


# -------------------------------------------------------------- config store

def test_transcribe_settings_defaults(tmp_path):
    cfg = Config(data_dir=tmp_path)
    st = transcribe_settings(cfg)
    assert st == {"model": DEFAULT_TRANSCRIBE_MODEL, "mode": DEFAULT_TRANSCRIBE_MODE,
                  "hotwords": []}
    assert DEFAULT_TRANSCRIBE_MODEL == "2.5"


def test_set_and_resolve_roundtrip(tmp_path):
    cfg = Config(data_dir=tmp_path)
    saved = set_transcribe_settings(cfg, model="2", mode="clean",
                                    hotwords=["MAI", "mai", "术语"])
    assert saved == {"model": "2", "mode": "clean", "hotwords": ["MAI", "术语"]}
    assert transcribe_settings(cfg) == saved
    # explicit overrides win for one run, stored values stay untouched
    one = resolve_transcribe(cfg, model="2.5", mode=None, hotwords=None)
    assert one["model"] == "2.5" and one["mode"] == "clean"
    assert transcribe_settings(cfg)["model"] == "2"


def test_unknown_values_raise_stable_codes(tmp_path):
    cfg = Config(data_dir=tmp_path)
    with pytest.raises(ValueError, match="unknown_model"):
        set_transcribe_settings(cfg, model="3")
    with pytest.raises(ValueError, match="unknown_mode"):
        set_transcribe_settings(cfg, mode="verbatimish")
    with pytest.raises(ValueError, match="too_long"):
        set_transcribe_settings(cfg, hotwords=["x" * 51])


def test_model_table_ids():
    assert TRANSCRIBE_MODELS["2.5"]["id"] == "mai-transcribe-2-5"
    assert TRANSCRIBE_MODELS["2"]["id"] == "mai-transcribe-2"
    assert transcribe_model_id("2") == "mai-transcribe-2"
    assert transcribe_model_id("nope") == "mai-transcribe-2-5"


# ------------------------------------------------------------ request shapes

def test_create_and_add_carry_the_selected_model():
    assert _create_body("t", "mai-transcribe-2-5") == {
        "0": {"title": "t", "modelId": "mai-transcribe-2-5"}}
    add = _add_body("c", "b64", "audio/mpeg", "a.mp3", "mai-transcribe-2-5")
    assert add["0"]["modelId"] == "mai-transcribe-2-5"
    assert add["0"]["conversationId"] == "c"


def test_stream_body_always_sends_mode_and_only_sends_hotwords_when_set():
    plain = _stream_body("c", "m", "mai-transcribe-2-5", "verbatim", "")
    opts = plain["transcribeOptions"]
    assert opts == {"diarize": True, "transcriptMode": "verbatim"}
    assert "hotwords" not in opts

    full = _stream_body("c", "m", "mai-transcribe-2-5", "clean", "杰克\nMAI")
    assert full["transcribeOptions"] == {
        "diarize": True, "transcriptMode": "clean", "hotwords": "杰克\nMAI"}
    assert full["modelId"] == "mai-transcribe-2-5"


# --------------------------------------------------------------- document

def test_document_records_the_provenance():
    tr = Transcript(
        words=[Word("hi", 0.0, 0.5, "1")],
        utterances=[Utterance("1", 0.0, 0.5, "hi", "ja")],
        duration_s=0.5, language="ja")
    st = StitchedTranscript(transcript=tr, audio_duration_s=0.5)
    doc = build_document(Path("a.mp3"), st, [], False,
                         {"model": "2", "mode": "clean",
                          "hotwords": ["a", "b"]})
    assert doc["engine"] == "playground_mai-transcribe"
    assert doc["model"] == "mai-transcribe-2"
    assert doc["transcribe_mode"] == "clean"
    assert doc["hotwords_count"] == 2
    assert "a" not in doc and "b" not in doc          # terms are never stored


# ------------------------------------------------------- 2.5 wordstream

def _entry(start: float, end: float, text: str, spk: str) -> SubEntry:
    return SubEntry(start, end, text, {spk}, False,
                    [Word(text, start, end, spk)])


def test_ordinary_abba_is_not_a_dialogue():
    """A B B A is two back-to-back turns, not a three-voice interleave."""
    entries = [_entry(0.0, 1.0, "A1", "1"), _entry(1.0, 2.0, "B1", "2"),
               _entry(2.0, 3.0, "B2", "2"), _entry(3.0, 4.0, "A2", "1")]
    out = detect_dialogue(entries, tolerance_s=0.2)
    assert [e.is_dialogue for e in out] == [False, False, False, False]


def test_true_xyzx_still_merges():
    entries = [_entry(0.0, 1.0, "A", "1"), _entry(1.0, 2.0, "B", "2"),
               _entry(2.0, 3.0, "C", "3"), _entry(3.0, 4.0, "A2", "1")]
    out = detect_dialogue(entries, tolerance_s=0.2, max_speakers=3)
    assert len(out) == 1 and out[0].is_dialogue


def test_zero_duration_punctuation_does_not_produce_zero_length_lines():
    """2.5 emits 、。？！ as start==end words sitting on the previous end."""
    rich = {"durationSec": 10.0, "utterances": [{
        "speaker": 1, "start": 0.0, "end": 10.0, "language": "ja",
        "text": "あ、い。う？",
        "words": [
            {"text": "あ", "start": 0.0, "end": 0.5},
            {"text": "、", "start": 0.5, "end": 0.5},
            {"text": "い", "start": 0.6, "end": 1.0},
            {"text": "。", "start": 1.0, "end": 1.0},
            {"text": "う", "start": 1.2, "end": 1.6},
            {"text": "？", "start": 1.6, "end": 1.6},
        ]}]}
    t = parse_rich(rich)
    assert sum(1 for w in t.words if w.end == w.start) == 3

    segs = segment_transcript(t, SegmentParams(), None)
    entries = process(segs, PostprocessParams(), audio_duration_s=10.0,
                      split_params=SegmentParams())
    assert entries
    assert all(e.end > e.start for e in entries)
    assert entries[-1].text.endswith("？")


def test_model_capabilities_match_the_catalogue():
    """Keyword biasing is a 2.5 capability: the site hides its box for 2
    (supportsContext unset), and the runner drops stored terms for it."""
    assert TRANSCRIBE_MODELS["2.5"]["hotwords"] is True
    assert TRANSCRIBE_MODELS["2"]["hotwords"] is False
