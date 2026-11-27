import wave
import subprocess
from pathlib import Path
from typing import List, Dict, Any, Tuple, Optional
import numpy as np
from voice_transcriber.core.audio import get_ffmpeg_path


def _agglomerative_cosine_cluster(
    X: np.ndarray,
    n_clusters: Optional[int] = None,
    distance_threshold: float = 0.45,
) -> np.ndarray:
    """Pure-NumPy average-linkage agglomerative clustering using cosine distance.
    Eliminates the scikit-learn dependency (whose Cython DLLs are blocked by Windows Smart App Control).
    """
    n_samples = len(X)
    if n_samples <= 1:
        return np.zeros(n_samples, dtype=np.int32)

    # Normalize rows to unit length so cosine distance = 1 - dot(u, v)
    norms = np.linalg.norm(X, axis=1, keepdims=True)
    norms = np.where(norms > 1e-8, norms, 1.0)
    X_norm = X / norms
    dist = np.clip(1.0 - (X_norm @ X_norm.T), 0.0, 2.0).astype(np.float64)
    np.fill_diagonal(dist, np.inf)

    clusters: List[List[int]] = [[i] for i in range(n_samples)]
    sizes = np.ones(n_samples, dtype=np.float64)
    active = np.ones(n_samples, dtype=bool)
    num_active = n_samples

    while num_active > 1:
        if n_clusters is not None and num_active <= n_clusters:
            break

        # Find closest active cluster pair (i, j)
        min_idx = int(np.argmin(dist))
        i, j = divmod(min_idx, n_samples)
        min_dist = dist[i, j]

        if not np.isfinite(min_dist):
            break
        if n_clusters is None and min_dist >= distance_threshold:
            break

        if i > j:
            i, j = j, i

        # Lance-Williams average-linkage update: d(i∪j, k) = (|i|*d(i,k) + |j|*d(j,k)) / (|i|+|j|)
        si, sj = sizes[i], sizes[j]
        total = si + sj
        new_dist = (si * dist[i] + sj * dist[j]) / total

        active[j] = False
        num_active -= 1
        sizes[i] = total
        clusters[i].extend(clusters[j])
        clusters[j] = []

        new_dist[~active] = np.inf
        new_dist[i] = np.inf
        dist[i, :] = new_dist
        dist[:, i] = new_dist
        dist[j, :] = np.inf
        dist[:, j] = np.inf

    labels = np.zeros(n_samples, dtype=np.int32)
    cluster_id = 0
    for idx in range(n_samples):
        if active[idx] and clusters[idx]:
            for member in clusters[idx]:
                labels[member] = cluster_id
            cluster_id += 1
    return labels


def _read_wav_slice(wf: wave.Wave_read, sr: int, nframes: int, start: float, end: float) -> np.ndarray:
    """Reads only the requested [start, end] time window from an open 16-bit mono WAV file."""
    dur = max(0.2, end - start)
    start_sample = min(nframes, max(0, int(max(0.0, start) * sr)))
    end_sample = min(nframes, max(start_sample, int(max(0.0, start + dur) * sr)))
    count = end_sample - start_sample
    if count <= 0:
        return np.zeros(0, dtype=np.float32)
    wf.setpos(start_sample)
    raw_bytes = wf.readframes(count)
    return np.frombuffer(raw_bytes, dtype=np.int16).astype(np.float32) / 32768.0


def load_audio_mono_16k(audio_path: Path) -> Tuple[np.ndarray, int]:
    """Loads a normalized 16kHz WAV file into an in-memory float32 numpy array.
    Runs instantaneously without spawning child processes.
    """
    try:
        with wave.open(str(audio_path), "rb") as wf:
            sr = wf.getframerate()
            nframes = wf.getnframes()
            data = np.frombuffer(wf.readframes(nframes), dtype=np.int16).astype(np.float32) / 32768.0
            return data, sr
    except Exception:
        # Fallback to FFmpeg stream decoding if wave fails
        ffmpeg_bin = get_ffmpeg_path()
        cmd = [
            ffmpeg_bin,
            "-nostdin",
            "-i", str(audio_path),
            "-f", "s16le",
            "-ac", "1",
            "-ar", "16000",
            "-",
        ]
        proc = subprocess.run(cmd, capture_output=True)
        if proc.returncode != 0 or not proc.stdout:
            return np.zeros(0, dtype=np.float32), 16000
        data = np.frombuffer(proc.stdout, dtype=np.int16).astype(np.float32) / 32768.0
        return data, 16000


def compute_audio_features(raw: np.ndarray) -> np.ndarray:
    """Computes acoustic spectral and energy features on an in-memory audio slice."""
    if len(raw) < 160:
        return np.zeros(32, dtype=np.float32)

    # Compute FFT magnitude spectrum
    window = np.hanning(min(len(raw), 2048))
    signal_slice = raw[:len(window)] * window
    fft_vals = np.abs(np.fft.rfft(signal_slice))

    # Divide spectrum into 16 frequency bands (bark-scale approximation)
    bands = np.array_split(fft_vals, 16)
    band_energies = [float(np.mean(b)) if len(b) > 0 else 0.0 for b in bands]

    # Temporal dynamics: RMS energy, zero-crossing rate, spectral centroid
    rms = float(np.sqrt(np.mean(raw**2)))
    zcr = float(np.mean(np.abs(np.diff(np.sign(raw)))) / 2.0)
    spectral_centroid = float(np.sum(np.arange(len(fft_vals)) * fft_vals) / (np.sum(fft_vals) + 1e-9))

    # Feature vector normalized
    features = np.array(band_energies + [rms, zcr, spectral_centroid / 1000.0], dtype=np.float32)
    norm = np.linalg.norm(features)
    if norm > 1e-6:
        features = features / norm

    # Pad or truncate to fixed 32 dimensions
    padded = np.zeros(32, dtype=np.float32)
    padded[:min(len(features), 32)] = features[:32]
    return padded


def extract_segment_features(audio_path: Path, start: float, duration: float) -> np.ndarray:
    """Backwards-compatible feature extractor for single audio slices."""
    audio_data, sr = load_audio_mono_16k(audio_path)
    if len(audio_data) == 0:
        return np.zeros(32, dtype=np.float32)
    start_sample = int(max(0.0, start) * sr)
    end_sample = min(len(audio_data), int(max(0.0, start + duration) * sr))
    return compute_audio_features(audio_data[start_sample:end_sample])


def diarize_segments(
    audio_path: Path,
    segments: List[Dict[str, Any]],
    num_speakers: int = 0,
    distance_threshold: float = 0.45,
) -> List[Dict[str, Any]]:
    """Assigns speaker labels (Speaker 1, Speaker 2, ...) to transcribed segments
    using in-memory acoustic feature extraction and Agglomerative Clustering.
    """
    if not segments:
        return []

    if len(segments) == 1:
        segments[0]["speaker"] = "Speaker 1"
        return segments

    features_list = []
    valid_indices = []

    # Stream segment windows lazily from WAV when possible to keep RAM low on 3h+ recordings
    try:
        with wave.open(str(audio_path), "rb") as wf:
            sr = wf.getframerate()
            nframes = wf.getnframes()
            if nframes == 0:
                for seg in segments:
                    seg["speaker"] = "Speaker 1"
                return segments
            for idx, seg in enumerate(segments):
                raw_slice = _read_wav_slice(wf, sr, nframes, seg.get("start", 0.0), seg.get("end", 0.0))
                feat = compute_audio_features(raw_slice)
                if np.any(feat):
                    features_list.append(feat)
                    valid_indices.append(idx)
    except Exception:
        audio_data, sr = load_audio_mono_16k(audio_path)
        if len(audio_data) == 0:
            for seg in segments:
                seg["speaker"] = "Speaker 1"
            return segments
        for idx, seg in enumerate(segments):
            start = seg.get("start", 0.0)
            dur = max(0.2, seg.get("end", 0.0) - start)
            start_sample = int(max(0.0, start) * sr)
            end_sample = min(len(audio_data), int(max(0.0, start + dur) * sr))
            feat = compute_audio_features(audio_data[start_sample:end_sample])
            if np.any(feat):
                features_list.append(feat)
                valid_indices.append(idx)

    if not features_list or len(features_list) < 2:
        for seg in segments:
            seg["speaker"] = "Speaker 1"
        return segments

    X = np.vstack(features_list)

    if num_speakers and num_speakers > 1:
        n_clusters = min(num_speakers, len(X))
        labels = _agglomerative_cosine_cluster(X, n_clusters=n_clusters)
    else:
        labels = _agglomerative_cosine_cluster(X, n_clusters=None, distance_threshold=distance_threshold)

    # Map cluster index 0, 1, 2 to human-readable 'Speaker 1', 'Speaker 2', etc.
    label_map = {}
    speaker_counter = 1

    for label in labels:
        if label not in label_map:
            label_map[label] = f"Speaker {speaker_counter}"
            speaker_counter += 1

    # Default all to Speaker 1 first
    for seg in segments:
        seg["speaker"] = "Speaker 1"

    # Assign predicted labels to valid segments
    for idx_in_valid, orig_idx in enumerate(valid_indices):
        predicted_cluster = labels[idx_in_valid]
        segments[orig_idx]["speaker"] = label_map[predicted_cluster]

    return segments
