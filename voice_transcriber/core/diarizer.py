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


def _hz_to_mel(hz: np.ndarray) -> np.ndarray:
    return 2595.0 * np.log10(1.0 + hz / 700.0)


def _mel_to_hz(mel: np.ndarray) -> np.ndarray:
    return 700.0 * (10.0 ** (mel / 2595.0) - 1.0)


def _build_mel_filterbank(sr: int = 16000, n_fft: int = 512, n_mels: int = 24) -> np.ndarray:
    """Builds a triangular Mel filterbank matrix (n_mels, n_fft // 2 + 1) in pure NumPy."""
    low_mel = _hz_to_mel(np.array(80.0))
    high_mel = _hz_to_mel(np.array(min(7600.0, sr / 2.0)))
    mel_points = np.linspace(low_mel, high_mel, n_mels + 2)
    hz_points = _mel_to_hz(mel_points)
    bins = np.floor((n_fft + 1) * hz_points / sr).astype(int)

    fbank = np.zeros((n_mels, n_fft // 2 + 1), dtype=np.float32)
    for m in range(1, n_mels + 1):
        left, center, right = bins[m - 1], bins[m], bins[m + 1]
        if center > left:
            for k in range(left, center):
                fbank[m - 1, k] = (k - left) / (center - left)
        if right > center:
            for k in range(center, right):
                fbank[m - 1, k] = (right - k) / (right - center)
    return fbank


def _build_dct_matrix(n_mfcc: int = 13, n_mels: int = 24) -> np.ndarray:
    """Orthogonal Type-II DCT matrix for converting log-mel energies into MFCCs."""
    n = np.arange(n_mels, dtype=np.float32)
    k = np.arange(n_mfcc, dtype=np.float32)[:, None]
    dct = np.cos(np.pi / n_mels * (n + 0.5) * k)
    dct[0] *= 1.0 / np.sqrt(n_mels)
    dct[1:] *= np.sqrt(2.0 / n_mels)
    return dct.astype(np.float32)


_MEL_FBANK_16K = _build_mel_filterbank(sr=16000, n_fft=512, n_mels=24)
_DCT_13X24 = _build_dct_matrix(n_mfcc=13, n_mels=24)


def compute_audio_features(raw: np.ndarray, sr: int = 16000) -> np.ndarray:
    """Computes full-segment voiced-frame MFCC + spectral statistics (32-D L2-normalized vector).
    Processes overlapping 25ms frames across the entire segment instead of a single window,
    giving substantially cleaner speaker separation in pure NumPy.
    """
    if len(raw) < 400:
        return np.zeros(32, dtype=np.float32)

    # Pre-emphasis filter to balance high-frequency vocal formants
    emphasized = np.append(raw[0], raw[1:] - 0.97 * raw[:-1]).astype(np.float32)

    frame_len = 400   # 25ms @ 16kHz
    hop_len = 160     # 10ms hop
    n_fft = 512

    num_frames = 1 + (len(emphasized) - frame_len) // hop_len
    # Cap analyzed frames per segment to keep long monologues fast (sample evenly across full segment)
    if num_frames > 300:
        indices = np.linspace(0, num_frames - 1, 300, dtype=int)
    else:
        indices = np.arange(num_frames, dtype=int)

    window = np.hanning(frame_len).astype(np.float32)
    frames = np.stack([emphasized[i * hop_len : i * hop_len + frame_len] for i in indices])

    # Energy gate: keep voiced frames (top 70% energy) so pauses don't skew speaker timbre
    frame_energy = np.mean(frames ** 2, axis=1)
    if np.max(frame_energy) < 1e-8:
        return np.zeros(32, dtype=np.float32)
    energy_thresh = max(1e-7, float(np.percentile(frame_energy, 30)))
    voiced = frames[frame_energy >= energy_thresh]
    if len(voiced) == 0:
        voiced = frames

    mag_spec = np.abs(np.fft.rfft(voiced * window, n=n_fft)) ** 2
    fbank = _MEL_FBANK_16K if sr == 16000 else _build_mel_filterbank(sr=sr, n_fft=n_fft, n_mels=24)
    mel_energies = np.maximum(mag_spec @ fbank.T, 1e-10)
    log_mel = np.log(mel_energies)
    mfcc = log_mel @ _DCT_13X24.T  # shape: (n_voiced, 13)

    # Drop C0 (overall loudness) so speaker identity isn't confused by mic distance; use C1..C12 mean & std
    mfcc_mean = np.mean(mfcc[:, 1:13], axis=0)          # 12 dims
    mfcc_std = np.std(mfcc[:, 1:13], axis=0)            # 12 dims

    # Spectral shape & vocal pitch-proxy cues across voiced frames
    freqs = np.linspace(0.0, sr / 2.0, n_fft // 2 + 1, dtype=np.float32)
    amp_spec = np.sqrt(mag_spec)
    spec_sum = np.sum(amp_spec, axis=1) + 1e-9
    centroid = float(np.mean(np.sum(amp_spec * freqs, axis=1) / spec_sum)) / 4000.0
    rolloff_cdf = np.cumsum(amp_spec, axis=1) / spec_sum[:, None]
    rolloff_bins = np.argmax(rolloff_cdf >= 0.85, axis=1)
    rolloff = float(np.mean(freqs[rolloff_bins])) / 8000.0
    zcr = float(np.mean(np.abs(np.diff(np.sign(voiced), axis=1))) / 2.0)

    # Low/mid/high vocal formant energy ratios (independent of absolute volume)
    low_band = float(np.mean(log_mel[:, :6]))
    mid_band = float(np.mean(log_mel[:, 6:14]))
    high_band = float(np.mean(log_mel[:, 14:]))
    formant_diff1 = (mid_band - low_band) / 10.0
    formant_diff2 = (high_band - mid_band) / 10.0

    # Combine into 32-D normalized speaker fingerprint (weighted toward timbre MFCCs)
    vec = np.concatenate([
        mfcc_mean,                                                    # 12
        mfcc_std * 0.5,                                               # 12
        np.array([centroid, rolloff, zcr, formant_diff1, formant_diff2, 0.0, 0.0, 0.0], dtype=np.float32),  # 8
    ]).astype(np.float32)

    norm = float(np.linalg.norm(vec))
    if norm > 1e-6:
        vec = vec / norm
    return vec


def extract_segment_features(audio_path: Path, start: float, duration: float) -> np.ndarray:
    """Backwards-compatible feature extractor for single audio slices."""
    audio_data, sr = load_audio_mono_16k(audio_path)
    if len(audio_data) == 0:
        return np.zeros(32, dtype=np.float32)
    start_sample = int(max(0.0, start) * sr)
    end_sample = min(len(audio_data), int(max(0.0, start + duration) * sr))
    return compute_audio_features(audio_data[start_sample:end_sample], sr=sr)


def diarize_segments(
    audio_path: Path,
    segments: List[Dict[str, Any]],
    num_speakers: int = 0,
    distance_threshold: float = 0.28,
) -> List[Dict[str, Any]]:
    """Assigns speaker labels (Speaker 1, Speaker 2, ...) to transcribed segments
    using full-segment MFCC acoustic fingerprints and Agglomerative Clustering.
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
                feat = compute_audio_features(raw_slice, sr=sr)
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
            feat = compute_audio_features(audio_data[start_sample:end_sample], sr=sr)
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
