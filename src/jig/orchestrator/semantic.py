"""Local vector encoders. Importing this module never loads or downloads a model."""

from __future__ import annotations

import hashlib
import math
from pathlib import Path
import re
from typing import Protocol, Sequence
import unicodedata


class Embedder(Protocol):
    """Change model_id when changing weights, tokenizer, pooling or preprocessing."""

    model_id: str

    def encode(self, text: str) -> Sequence[float]: ...


class HashEmbedder:
    """Deterministic lexical baseline for words and adjacent CJK characters."""

    model_id = "jig:lexical:1024:v1"

    def encode(self, text: str) -> list[float]:
        values = [0.0] * 1024
        text = unicodedata.normalize("NFKC", text).casefold()
        for word in re.findall(r"[\u3400-\u9fff]+|[^\W_\u3400-\u9fff]+", text):
            if "\u3400" <= word[0] <= "\u9fff" and len(word) > 1:
                tokens = [word[i:i+2] for i in range(len(word) - 1)]
            else:
                tokens = [word]
            for token in tokens:
                code = hashlib.blake2s(token.encode(), digest_size=2).digest()
                index = int.from_bytes(code, "little") % len(values)
                values[index] += 1.0 if code[1] < 128 else -1.0
        return values


class OnnxEmbedder:
    """CPU sentence encoder for a trusted local MiniLM model and tokenizer.json."""

    def __init__(self, directory: str | Path):
        root = Path(directory)
        model = root / "model.onnx"
        tokenizer = root / "tokenizer.json"
        if not model.is_file() or not tokenizer.is_file():
            raise FileNotFoundError("A local model.onnx and tokenizer.json are required")
        import onnxruntime as ort
        from tokenizers import Tokenizer

        fingerprint = hashlib.sha256()
        for path in (model, tokenizer):
            with path.open("rb") as stream:
                for chunk in iter(lambda: stream.read(1024 * 1024), b""):
                    fingerprint.update(chunk)
        self.model_id = "jig:onnx:mean:256:" + fingerprint.hexdigest()
        self._tokenizer = Tokenizer.from_file(str(tokenizer))
        self._tokenizer.no_padding()
        self._tokenizer.enable_truncation(max_length=256)
        options = ort.SessionOptions()
        options.intra_op_num_threads = 1
        self._model = ort.InferenceSession(str(model), sess_options=options,
                                           providers=["CPUExecutionProvider"])
        self._inputs = [item.name for item in self._model.get_inputs()]

    def encode(self, text: str) -> list[float]:
        import numpy as np

        tokens = self._tokenizer.encode(text)
        values = {"input_ids": tokens.ids, "attention_mask": tokens.attention_mask,
                  "token_type_ids": tokens.type_ids}
        inputs = {name: np.asarray([values[name]], dtype=np.int64) for name in self._inputs}
        output = self._model.run(None, inputs)[0]
        if output.ndim == 3:
            # One input at a time, with padding disabled.
            output = output.mean(axis=1)
        if output.ndim != 2 or output.shape[0] != 1:
            raise ValueError("Unexpected encoder output")
        return output[0].tolist()


def unit_vector(encoder: Embedder, text: str) -> tuple[float, ...]:
    if not text.strip():
        raise ValueError("Cannot encode empty text")
    values = tuple(float(x) for x in encoder.encode(text))
    norm = math.hypot(*values)
    if not 0 < len(values) <= 65536 or not math.isfinite(norm) or not norm:
        raise ValueError("Invalid encoder vector")
    return tuple(x / norm for x in values)


def cosine(first: Sequence[float], second: Sequence[float]) -> float:
    """Dot product of unit vectors, allowing for float32 rounding in storage."""
    score = math.fsum(a * b for a, b in zip(first, second, strict=True))
    if not math.isfinite(score) or abs(score) > 1.00001:
        raise ValueError("Invalid cosine score")
    return max(-1.0, min(1.0, score))
