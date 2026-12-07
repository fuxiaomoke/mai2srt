"""Re-transcription protection: the timestamped archive, the project lookup the
confirm dialog reads, and the job flag that carries the user's answer.

Policy (user-decided): whenever a successful project already exists for the
exact audio path, the transcribe page asks before overwriting. "Keep" copies
the old .mai.json (+ paired edit record) to ``<stem>_YYYYMMDDHHMMSS.mai.json``;
the fresh result still lands on the original name. The SRT is deliberately NOT
archived -- subtitles follow the audio and can be re-exported at any time.
"""
from __future__ import annotations

import json
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from fastapi.testclient import TestClient  # noqa: E402

from mai2srt import runner  # noqa: E402
from mai2srt.config import Config, projects_dir, set_projects_dir  # noqa: E402
from mai2srt.server.app import create_app  # noqa: E402
from mai2srt.storage import archive_beside, project_info  # noqa: E402

STAMP = "20261207164530"


def _cfg(tmp_path: Path) -> Config:
    cfg = Config(data_dir=tmp_path / "home")
    set_projects_dir(cfg, tmp_path / "projects")
    (tmp_path / "projects").mkdir(parents=True, exist_ok=True)
    return cfg


def _audio(tmp_path: Path, name: str = "a.mp3") -> Path:
    p = tmp_path / name
    p.write_bytes(b"ID3")
    return p


def _project(cfg: Config, audio: Path, doc: dict) -> Path:
    p = projects_dir(cfg) / (audio.stem + ".mai.json")
    p.write_text(json.dumps({"source": str(audio), **doc}), encoding="utf-8")
    return p


def test_archive_beside_uses_compact_timestamp_and_keeps_the_original(tmp_path):
    src = tmp_path / "a.mai.json"
    src.write_text('{"source": "x"}', encoding="utf-8")
    dst = archive_beside(src, STAMP)
    assert dst == tmp_path / f"a_{STAMP}.mai.json"
    assert dst.read_text(encoding="utf-8") == src.read_text(encoding="utf-8")
    # a copy, never a move: the fresh run still writes the original path
    assert src.exists()


def test_archive_beside_copies_the_paired_edit_record(tmp_path):
    src = tmp_path / "a.mai.json"
    src.write_text("{}", encoding="utf-8")
    edit = tmp_path / "a.mai.edit.json"
    edit.write_text('{"origin": "llm"}', encoding="utf-8")
    dst = archive_beside(src, STAMP)
    copied = tmp_path / f"a_{STAMP}.mai.edit.json"
    assert dst is not None
    assert copied.read_text(encoding="utf-8") == edit.read_text(encoding="utf-8")


def test_archive_beside_collision_gets_a_numbered_sibling(tmp_path):
    src = tmp_path / "a.mai.json"
    src.write_text("{}", encoding="utf-8")
    (tmp_path / f"a_{STAMP}.mai.json").write_text("{}", encoding="utf-8")
    dst = archive_beside(src, STAMP)
    assert dst is not None
    assert dst.name == f"a_{STAMP} 2.mai.json"


def test_archive_beside_missing_file_is_a_noop(tmp_path):
    assert archive_beside(tmp_path / "missing.mai.json", STAMP) is None


def test_project_info_matches_only_the_same_audio(tmp_path):
    cfg = _cfg(tmp_path)
    audio = _audio(tmp_path)
    _project(cfg, audio, {
        "model": "mai-transcribe-2-5",
        "transcribe_mode": "clean",
        "hotwords_count": 3,
    })
    info = project_info(cfg, audio)
    assert info is not None
    assert info["name"] == "a.mai.json"
    assert info["model"] == "mai-transcribe-2-5"
    assert info["mode"] == "clean"
    assert info["hotwords_count"] == 3
    # a different audio that merely shares the stem is NOT at risk: the run
    # gets a numbered sibling instead, so no prompt is needed
    assert project_info(cfg, _audio(tmp_path, "b.mp3")) is None


def test_project_info_tolerates_a_legacy_document(tmp_path):
    cfg = _cfg(tmp_path)
    audio = _audio(tmp_path)
    _project(cfg, audio, {})           # pre-2.5 file: no provenance fields
    info = project_info(cfg, audio)
    assert info is not None
    assert info["model"] is None and info["mode"] is None
    assert info["hotwords_count"] is None


def test_existing_endpoint_reports_the_project_and_its_label(tmp_path):
    cfg = _cfg(tmp_path)
    audio = _audio(tmp_path)
    _project(cfg, audio, {
        "model": "mai-transcribe-2-5",
        "transcribe_mode": "verbatim",
        "hotwords_count": 2,
    })
    with TestClient(create_app(cfg)) as c:
        body = c.get("/api/projects/existing",
                     params={"audio": str(audio)}).json()
    assert body["exists"] is True
    assert body["name"] == "a.mai.json"
    assert body["model_label"] == "MAI-Transcribe-2.5"
    assert body["mode"] == "verbatim"
    assert body["hotwords_count"] == 2


def test_existing_endpoint_absent_and_missing_audio(tmp_path):
    cfg = _cfg(tmp_path)
    audio = _audio(tmp_path)
    with TestClient(create_app(cfg)) as c:
        assert c.get("/api/projects/existing",
                     params={"audio": str(audio)}).json() == {"exists": False}
        r = c.get("/api/projects/existing",
                  params={"audio": str(tmp_path / "missing.mp3")})
        assert r.status_code == 400


def test_job_forwards_archive_existing_to_the_runner(tmp_path, monkeypatch):
    seen: list[bool] = []

    async def fake_run_full(cfg, audio, **kw):
        seen.append(kw.get("archive_existing"))
        return runner.RunResult(
            doc={}, srt="", json_path=tmp_path / "x.mai.json",
            srt_path=tmp_path / "x.srt", words=1, entries=1, dialogue=0)

    monkeypatch.setattr(runner, "run_full", fake_run_full)
    audio = _audio(tmp_path)
    with TestClient(create_app(_cfg(tmp_path))) as c:
        r = c.post("/api/jobs", json={
            "kind": "run", "audio_path": str(audio), "use_llm": False,
            "archive_existing": True,
        })
        assert r.status_code == 200, r.text
        for _ in range(200):
            if seen:
                break
            time.sleep(0.01)
    assert seen == [True]
