import uuid
import pytest
from pathlib import Path
from fastapi.testclient import TestClient
from voice_transcriber.api.routes import app
from voice_transcriber.core import database
from voice_transcriber.config import UPLOAD_DIR


@pytest.fixture
def client(monkeypatch):
    monkeypatch.delenv("APP_ACCESS_CODE", raising=False)
    return TestClient(app)


def test_api_recordings_and_export(client):
    database.init_db()
    rec_id = str(uuid.uuid4())

    # Create dummy file
    dummy_file = UPLOAD_DIR / f"{rec_id}.wav"
    dummy_file.write_bytes(b"RIFF" + b"\x00" * 100)

    try:
        database.create_recording(rec_id, "test_api.wav", str(dummy_file), "API Test Session")
        database.save_segments(rec_id, [
            {"start": 0.0, "end": 2.0, "text": "Testing API", "speaker": "Speaker 1"}
        ])

        # Test list recordings
        res = client.get("/api/recordings")
        assert res.status_code == 200
        items = res.json()
        assert any(r["id"] == rec_id for r in items)

        # Test get detail
        res = client.get(f"/api/recordings/{rec_id}")
        assert res.status_code == 200
        data = res.json()
        assert data["recording"]["title"] == "API Test Session"
        assert len(data["segments"]) == 1

        # Test PDF export
        res = client.get(f"/api/recordings/{rec_id}/export?format=pdf")
        assert res.status_code == 200
        assert res.headers["content-type"] == "application/pdf"
        assert res.content.startswith(b"%PDF")

        # Test Markdown export
        res = client.get(f"/api/recordings/{rec_id}/export?format=md")
        assert res.status_code == 200
        assert "API Test Session" in res.text

        # Test Audio streaming with HTTP Range
        # 1. Standard range
        res = client.get(f"/api/audio/{rec_id}", headers={"Range": "bytes=0-9"})
        assert res.status_code == 206
        assert len(res.content) == 10
        assert res.headers["content-range"] == f"bytes 0-9/{len(dummy_file.read_bytes())}"

        # 2. Suffix range (bytes=-20)
        res = client.get(f"/api/audio/{rec_id}", headers={"Range": "bytes=-20"})
        assert res.status_code == 206
        assert len(res.content) == 20

        # 3. Out-of-bounds range -> 416
        res = client.get(f"/api/audio/{rec_id}", headers={"Range": "bytes=999999-"})
        assert res.status_code == 416

        # 4. Failed recording state exposes error_message
        database.update_recording_status(rec_id, status="failed", error_message="Disk full error")
        res = client.get(f"/api/recordings/{rec_id}")
        assert res.status_code == 200
        assert res.json()["recording"]["status"] == "failed"
        assert res.json()["recording"]["error_message"] == "Disk full error"

        # 5. Malformed summary JSON is rejected by save_recording_summary
        with pytest.raises(Exception):
            database.save_recording_summary(rec_id, "{not-valid-json")

    finally:
        database.delete_recording(rec_id)
        if dummy_file.exists():
            dummy_file.unlink()


def test_security_auth_gate_and_ssrf(monkeypatch):
    monkeypatch.setenv("APP_ACCESS_CODE", "test-secret-99")
    c = TestClient(app)

    # Unauthenticated request blocked
    assert c.get("/api/recordings").status_code == 401
    assert c.get("/api/auth/status").json() == {"auth_required": True, "authenticated": False}

    # Wrong passcode rejected
    assert c.post("/api/auth/login", json={"passcode": "wrong"}).status_code == 401

    # Valid passcode sets cookie and grants access
    login = c.post("/api/auth/login", json={"passcode": "test-secret-99"})
    assert login.status_code == 200
    assert c.get("/api/recordings").status_code == 200

    # SSRF protection on ollama_host
    bad_host = c.post("/api/llm/config", json={"provider": "ollama", "ollama_host": "http://169.254.169.254"})
    assert bad_host.status_code == 400


def test_long_form_chunking_preserves_middle():
    from voice_transcriber.core.summarizer import chunk_transcript_for_llm

    segments = [
        {"start_time": i * 30, "end_time": (i + 1) * 30, "speaker": f"Speaker {(i % 2) + 1}", "text": f"MARKER_{i} " + ("word " * 60)}
        for i in range(80)
    ]
    chunks = chunk_transcript_for_llm(segments, chunk_chars=5000)
    assert len(chunks) >= 3
    joined = "\n".join(chunks)
    assert "MARKER_0" in joined
    assert "MARKER_40" in joined  # Middle of recording is preserved, never dropped
    assert "MARKER_79" in joined


def test_mfcc_diarization_separates_two_voices():
    import numpy as np
    from voice_transcriber.core.diarizer import compute_audio_features, _agglomerative_cosine_cluster

    sr = 16000
    t = np.linspace(0, 1.5, int(sr * 1.5), endpoint=False, dtype=np.float32)
    # Two synthetically distinct vocal formant profiles (deep male-like vs bright female-like)
    voice_a = (0.5 * np.sin(2 * np.pi * 130 * t) + 0.3 * np.sin(2 * np.pi * 450 * t) + 0.1 * np.sin(2 * np.pi * 900 * t)).astype(np.float32)
    voice_b = (0.4 * np.sin(2 * np.pi * 260 * t) + 0.4 * np.sin(2 * np.pi * 1400 * t) + 0.25 * np.sin(2 * np.pi * 2600 * t)).astype(np.float32)

    feats = np.vstack([
        compute_audio_features(voice_a, sr),
        compute_audio_features(voice_b, sr),
        compute_audio_features(voice_a * 0.7, sr),  # Different volume, same voice
        compute_audio_features(voice_b * 1.2, sr),
    ])
    labels = _agglomerative_cosine_cluster(feats, n_clusters=2)
    assert labels[0] == labels[2]
    assert labels[1] == labels[3]
    assert labels[0] != labels[1]


def test_crash_recovery_marks_stuck_jobs():
    database.init_db()
    rec_id = str(uuid.uuid4())
    try:
        database.create_recording(rec_id, "stuck.m4a", "/tmp/stuck.m4a", "Stuck Recording")
        database.update_recording_status(rec_id, status="transcribing", progress=45.0)
        recovered = database.recover_interrupted_recordings()
        assert recovered >= 1
        rec = database.get_recording(rec_id)
        assert rec["status"] == "failed"
        assert "Retry" in (rec["error_message"] or "")
    finally:
        database.delete_recording(rec_id)
