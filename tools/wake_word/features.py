"""Exact openWakeWord streaming feature extractor (16 kHz PCM16 -> [16, 96] embeddings).

Matches the Android native OnnxWakeWordDetector bit-for-bit:
  - Raw int16 PCM cast directly to float32 in [-32768.0, 32767.0] (unscaled!)
  - Strict 1280-sample (80 ms) hop with 480-sample (3 * 160) left context -> [1, 1760]
  - melspectrogram.onnx -> 8 mel frames -> mel / 10.0 + 2.0
  - 76-frame sliding mel buffer -> embedding_model.onnx -> 1 embedding frame [96]
  - 16-frame sliding embedding buffer -> [1, 16, 96] classifier input
  - Pre-filled silence baseline on reset() (exact zero-input mel & embedding baseline)
"""

from __future__ import annotations

from pathlib import Path
from typing import Iterable, Sequence

import numpy as np
import onnxruntime as ort

SAMPLE_RATE = 16_000
HOP_SAMPLES = 1_280          # 80 ms per frame
MEL_CONTEXT_SAMPLES = 480    # 3 * 160 left overlap -> 1760 samples yields exactly 8 mel frames
MEL_CHUNK_SAMPLES = HOP_SAMPLES + MEL_CONTEXT_SAMPLES  # 1760
MEL_BINS = 32
MEL_FRAMES_PER_HOP = 8
MEL_WINDOW_FRAMES = 76
EMBEDDING_DIM = 96
EMBEDDING_WINDOW_FRAMES = 16


def default_assets_dir() -> Path:
    return Path(__file__).resolve().parents[2] / "kotlin" / "app" / "src" / "main" / "assets"


def _make_session(
    model_path: Path | str,
    intra_threads: int = 1,
    use_cuda: bool = False,
) -> ort.InferenceSession:
    opts = ort.SessionOptions()
    opts.intra_op_num_threads = intra_threads
    opts.inter_op_num_threads = 1
    opts.graph_optimization_level = ort.GraphOptimizationLevel.ORT_ENABLE_ALL
    providers = ["CUDAExecutionProvider", "CPUExecutionProvider"] if use_cuda else ["CPUExecutionProvider"]
    return ort.InferenceSession(str(model_path), sess_options=opts, providers=providers)


class StreamingFeatureExtractor:
    """Bit-exact Python twin of openWakeWord & Android OnnxWakeWordDetector streaming."""

    def __init__(
        self,
        assets_dir: Path | str | None = None,
        intra_threads: int = 1,
        use_cuda: bool = False,
    ) -> None:
        assets = Path(assets_dir) if assets_dir is not None else default_assets_dir()
        self.melspec_path = assets / "melspectrogram.onnx"
        self.embedding_path = assets / "embedding_model.onnx"
        # melspectrogram.onnx always runs batch_size=1 on CPU (0.15ms/hop, avoids GPU launch overhead)
        self.melspec_sess = _make_session(self.melspec_path, intra_threads=intra_threads, use_cuda=False)
        self.embedding_sess = _make_session(self.embedding_path, intra_threads=intra_threads, use_cuda=use_cuda)
        self.use_cuda = use_cuda and ("CUDAExecutionProvider" in self.embedding_sess.get_providers())
        self.mel_input_name = self.melspec_sess.get_inputs()[0].name
        self.emb_input_name = self.embedding_sess.get_inputs()[0].name

        # Compute exact silence baselines once (matches Android reset() pre-fill).
        zeros = np.zeros((1, MEL_CHUNK_SAMPLES), dtype=np.float32)
        sil_mel = self.melspec_sess.run(None, {self.mel_input_name: zeros})[0]
        sil_mel = np.squeeze(sil_mel, axis=(0, 1)) / 10.0 + 2.0  # (8, 32)
        self.silence_mel_frame = sil_mel[0].astype(np.float32)  # (32,)
        sil_mel_win = np.tile(self.silence_mel_frame[None, :], (MEL_WINDOW_FRAMES, 1))
        sil_emb = self.embedding_sess.run(
            None, {self.emb_input_name: sil_mel_win[None, :, :, None].astype(np.float32)}
        )[0]
        self.silence_embedding = sil_emb[0, 0, 0, :].astype(np.float32)  # (96,)

        self.reset()

    def reset(self) -> None:
        self._pcm_tail = np.zeros(MEL_CONTEXT_SAMPLES, dtype=np.float32)
        self._pcm_pending = np.empty(0, dtype=np.float32)
        self._mel_buf = np.tile(self.silence_mel_frame[None, :], (MEL_WINDOW_FRAMES, 1)).astype(np.float32)
        self._emb_buf = np.tile(self.silence_embedding[None, :], (EMBEDDING_WINDOW_FRAMES, 1)).astype(np.float32)

    def push_pcm_int16(self, pcm: np.ndarray) -> list[np.ndarray]:
        """Push arbitrary-length int16 PCM; returns list of [16, 96] feature windows (1 per 80 ms hop)."""
        arr = np.asarray(pcm, dtype=np.int16).astype(np.float32)
        if self._pcm_pending.size > 0:
            arr = np.concatenate([self._pcm_pending, arr])
        n_hops = arr.size // HOP_SAMPLES
        rem = arr.size % HOP_SAMPLES
        self._pcm_pending = arr[n_hops * HOP_SAMPLES :] if rem else np.empty(0, dtype=np.float32)
        if n_hops == 0:
            return []

        windows: list[np.ndarray] = []
        full = np.concatenate([self._pcm_tail, arr[: n_hops * HOP_SAMPLES]])
        chunks = np.stack(
            [full[i * HOP_SAMPLES : i * HOP_SAMPLES + MEL_CHUNK_SAMPLES] for i in range(n_hops)],
            axis=0,
        )  # (n_hops, 1760)
        self._pcm_tail = full[-MEL_CONTEXT_SAMPLES:].copy()

        mels = np.empty((n_hops, MEL_FRAMES_PER_HOP, MEL_BINS), dtype=np.float32)
        for i in range(n_hops):
            # Must run batch_size=1: melspectrogram.onnx ReduceMax spans the batch dimension!
            out = self.melspec_sess.run(None, {self.mel_input_name: chunks[i : i + 1]})[0]
            mels[i] = out[0, 0, :, :] / 10.0 + 2.0

        mel_windows = np.empty((n_hops, MEL_WINDOW_FRAMES, MEL_BINS, 1), dtype=np.float32)
        for i in range(n_hops):
            self._mel_buf = np.concatenate([self._mel_buf[MEL_FRAMES_PER_HOP:], mels[i]], axis=0)
            mel_windows[i, :, :, 0] = self._mel_buf

        embs = self.embedding_sess.run(None, {self.emb_input_name: mel_windows})[0][:, 0, 0, :]  # (n_hops, 96)
        for i in range(n_hops):
            self._emb_buf = np.concatenate([self._emb_buf[1:], embs[i : i + 1]], axis=0)
            windows.append(self._emb_buf.copy())
        return windows

    def extract_mel_windows(self, pcm_int16: np.ndarray, pad_end: bool = True) -> np.ndarray:
        """Compute exact streaming (n_hops, 76, 32, 1) mel windows ready for embedding_model.onnx."""
        pcm = np.asarray(pcm_int16, dtype=np.int16)
        if pcm.size == 0:
            return np.empty((0, MEL_WINDOW_FRAMES, MEL_BINS, 1), dtype=np.float32)
        if pad_end:
            rem = pcm.size % HOP_SAMPLES
            if rem != 0:
                pcm = np.concatenate([pcm, np.zeros(HOP_SAMPLES - rem, dtype=np.int16)])
        n_hops = pcm.size // HOP_SAMPLES
        if n_hops == 0:
            return np.empty((0, MEL_WINDOW_FRAMES, MEL_BINS, 1), dtype=np.float32)

        full = np.concatenate([np.zeros(MEL_CONTEXT_SAMPLES, dtype=np.float32), pcm[: n_hops * HOP_SAMPLES].astype(np.float32)])
        chunks = np.lib.stride_tricks.sliding_window_view(full, MEL_CHUNK_SAMPLES)[::HOP_SAMPLES]
        chunks = np.ascontiguousarray(chunks, dtype=np.float32)

        # Must run batch_size=1 per hop: melspectrogram.onnx ReduceMax spans batch dim!
        mels = np.empty((n_hops, MEL_FRAMES_PER_HOP, MEL_BINS), dtype=np.float32)
        for i in range(n_hops):
            out = self.melspec_sess.run(None, {self.mel_input_name: chunks[i : i + 1]})[0]
            mels[i] = out[0, 0, :, :] / 10.0 + 2.0
        mels = mels.reshape(n_hops * MEL_FRAMES_PER_HOP, MEL_BINS)

        sil_prefix = np.tile(self.silence_mel_frame[None, :], (MEL_WINDOW_FRAMES - MEL_FRAMES_PER_HOP, 1))
        mel_stream = np.concatenate([sil_prefix, mels], axis=0).astype(np.float32)
        return np.stack(
            [mel_stream[i * MEL_FRAMES_PER_HOP : i * MEL_FRAMES_PER_HOP + MEL_WINDOW_FRAMES] for i in range(n_hops)],
            axis=0,
        )[..., None]

    def embed_mel_windows(self, mel_wins: np.ndarray) -> np.ndarray:
        """Run embedding_model.onnx over (N, 76, 32, 1) mel windows -> (N, 96) embeddings."""
        if mel_wins.shape[0] == 0:
            return np.empty((0, EMBEDDING_DIM), dtype=np.float32)
        bs = 1024 if self.use_cuda else 128
        emb_parts = []
        for s in range(0, mel_wins.shape[0], bs):
            out = self.embedding_sess.run(None, {self.emb_input_name: mel_wins[s : s + bs]})[0]
            emb_parts.append(out[:, 0, 0, :])
        return np.concatenate(emb_parts, axis=0).astype(np.float32)

    def extract_embeddings(self, pcm_int16: np.ndarray, pad_end: bool = True) -> np.ndarray:
        """Reset state and extract per-80ms-hop embeddings (T, 96) for a clip."""
        mel_wins = self.extract_mel_windows(pcm_int16, pad_end=pad_end)
        return self.embed_mel_windows(mel_wins)

    def embeddings_to_windows(self, embeddings: np.ndarray, prepend_silence: bool = True) -> np.ndarray:
        """Convert (T, 96) embeddings into (T, 16, 96) sliding windows matching reset() streaming."""
        if embeddings.shape[0] == 0:
            return np.empty((0, EMBEDDING_WINDOW_FRAMES, EMBEDDING_DIM), dtype=np.float32)
        if prepend_silence:
            sil_prefix = np.tile(self.silence_embedding[None, :], (EMBEDDING_WINDOW_FRAMES - 1, 1))
            stream = np.concatenate([sil_prefix, embeddings], axis=0)
        else:
            if embeddings.shape[0] < EMBEDDING_WINDOW_FRAMES:
                return np.empty((0, EMBEDDING_WINDOW_FRAMES, EMBEDDING_DIM), dtype=np.float32)
            stream = embeddings
        n_win = stream.shape[0] - EMBEDDING_WINDOW_FRAMES + 1
        return np.stack([stream[i : i + EMBEDDING_WINDOW_FRAMES] for i in range(n_win)], axis=0).astype(np.float32)


class WakeWordScorer:
    """Runs any openWakeWord classifier ONNX ([1, 16, 96] -> [1, 1]) over streaming audio."""

    def __init__(
        self,
        model_path: Path | str,
        extractor: StreamingFeatureExtractor | None = None,
        intra_threads: int = 1,
    ) -> None:
        self.model_path = Path(model_path)
        self.extractor = extractor or StreamingFeatureExtractor(intra_threads=intra_threads)
        self.sess = _make_session(self.model_path, intra_threads=intra_threads)
        self.input_name = self.sess.get_inputs()[0].name
        self.output_name = self.sess.get_outputs()[0].name
        # Detect if batch dimension is fixed to 1 (like v1) or dynamic
        in_shape = self.sess.get_inputs()[0].shape
        self._fixed_batch_one = isinstance(in_shape[0], int) and in_shape[0] == 1

    def score_windows(self, windows: np.ndarray) -> np.ndarray:
        """Score (N, 16, 96) float32 windows -> (N,) float32 probabilities."""
        if windows.shape[0] == 0:
            return np.empty(0, dtype=np.float32)
        windows = np.ascontiguousarray(windows, dtype=np.float32)
        if self._fixed_batch_one:
            scores = np.empty(windows.shape[0], dtype=np.float32)
            for i in range(windows.shape[0]):
                scores[i] = float(self.sess.run([self.output_name], {self.input_name: windows[i : i + 1]})[0][0, 0])
            return scores
        out_parts = []
        for s in range(0, windows.shape[0], 512):
            out = self.sess.run([self.output_name], {self.input_name: windows[s : s + 512]})[0]
            out_parts.append(out.reshape(-1))
        return np.concatenate(out_parts, axis=0).astype(np.float32)

    def score_pcm(self, pcm_int16: np.ndarray) -> np.ndarray:
        embs = self.extractor.extract_embeddings(pcm_int16, pad_end=True)
        wins = self.extractor.embeddings_to_windows(embs, prepend_silence=True)
        return self.score_windows(wins)


def simulate_activation_policy(
    scores: Sequence[float] | np.ndarray,
    threshold: float,
    consecutive_frames: int,
    peak_score: float,
    reset_threshold: float,
    rearm_frames: int = 125,  # 10 s / 0.08 s = 125 frames
    instant_first_beat_score: float = float("inf"),
) -> list[int]:
    """Exact mirror of WakeWordActivationPolicy.kt streak/hysteresis logic on 80 ms score streams.

    Returns list of frame indices where wake activation fires.
    """
    activations: list[int] = []
    seen_quiet = True
    consecutive = 0
    streak_peak = 0.0
    suppress_until = -1

    for idx, s in enumerate(scores):
        sf = float(s)
        if not np.isfinite(sf):
            consecutive = 0
            streak_peak = 0.0
            continue
        if sf < reset_threshold:
            seen_quiet = True
            consecutive = 0
            streak_peak = 0.0
            continue
        if idx < suppress_until:
            seen_quiet = False
            consecutive = 0
            streak_peak = 0.0
            continue
        if not seen_quiet:
            consecutive = 0
            streak_peak = 0.0
            continue
        if sf < threshold:
            consecutive = 0
            streak_peak = 0.0
            continue

        consecutive += 1
        if sf > streak_peak:
            streak_peak = sf
        regular_streak = consecutive >= consecutive_frames and streak_peak >= peak_score
        instant_beat1 = consecutive == 1 and sf >= instant_first_beat_score
        if regular_streak or instant_beat1:
            activations.append(idx)
            seen_quiet = False
            consecutive = 0
            streak_peak = 0.0
            suppress_until = idx + rearm_frames
    return activations


if __name__ == "__main__":
    # Parity self-test: push_pcm_int16 (chunk-by-chunk) vs extract_embeddings (batched)
    rng = np.random.default_rng(42)
    pcm = rng.integers(-12000, 12000, size=16000 * 3, dtype=np.int16)
    ext = StreamingFeatureExtractor()
    # Chunk-by-chunk with Android AudioCapture's 2048-sample read size!
    ext.reset()
    stream_wins = []
    for i in range(0, len(pcm), 2048):
        stream_wins.extend(ext.push_pcm_int16(pcm[i : i + 2048]))
    stream_arr = np.stack(stream_wins, axis=0)
    batch_embs = ext.extract_embeddings(pcm[: len(stream_wins) * HOP_SAMPLES], pad_end=False)
    batch_arr = ext.embeddings_to_windows(batch_embs, prepend_silence=True)
    max_diff = float(np.max(np.abs(stream_arr - batch_arr)))
    print(f"Streaming (2048-sample chunks) vs batched parity: shape={stream_arr.shape}, max_abs_diff={max_diff:.2e}")
    assert max_diff < 1e-5, f"Parity mismatch: {max_diff}"
