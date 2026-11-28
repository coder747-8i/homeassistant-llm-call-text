"""Silero VAD (v5 ONNX) without torch: tells speech from silence in 32 ms chunks."""

from __future__ import annotations

import numpy as np
import onnxruntime

SAMPLE_RATE = 16000
CHUNK_SAMPLES = 512  # 32 ms at 16 kHz
_CONTEXT_SAMPLES = 64


class SileroVAD:
    def __init__(self, model_path: str) -> None:
        opts = onnxruntime.SessionOptions()
        opts.inter_op_num_threads = 1
        opts.intra_op_num_threads = 1
        self._session = onnxruntime.InferenceSession(
            model_path, sess_options=opts, providers=["CPUExecutionProvider"]
        )
        self._sr = np.array(SAMPLE_RATE, dtype=np.int64)
        self.reset()

    def reset(self) -> None:
        self._state = np.zeros((2, 1, 128), dtype=np.float32)
        self._context = np.zeros((1, _CONTEXT_SAMPLES), dtype=np.float32)

    def __call__(self, chunk: np.ndarray) -> float:
        """Speech probability (0..1) for 512 int16 or float32 samples."""
        if chunk.dtype == np.int16:
            chunk = chunk.astype(np.float32) / 32768.0
        x = np.concatenate([self._context, chunk.reshape(1, CHUNK_SAMPLES)], axis=1)
        out, self._state = self._session.run(
            None, {"input": x, "state": self._state, "sr": self._sr}
        )
        self._context = x[:, -_CONTEXT_SAMPLES:]
        return float(out[0][0])
