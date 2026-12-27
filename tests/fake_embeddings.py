"""A deterministic embedding model: texts that share words get similar vectors. No API key needed."""

import re
import zlib
from collections.abc import Sequence

from pydantic_ai.embeddings import EmbeddingModel, EmbeddingResult, EmbeddingSettings
from pydantic_ai.embeddings.result import EmbedInputType


class WordEmbeddingModel(EmbeddingModel):
    def __init__(self, model_name: str = "words", dimensions: int = 256) -> None:
        super().__init__()
        self._model_name = model_name
        self._dimensions = dimensions
        self.batches: list[tuple[str, int]] = []  # (input type, number of texts) per request

    @property
    def model_name(self) -> str:
        return self._model_name

    @property
    def system(self) -> str:
        return "fake"

    async def embed(
        self, inputs: str | Sequence[str], *, input_type: EmbedInputType, settings: EmbeddingSettings | None = None
    ) -> EmbeddingResult:
        texts, _ = self.prepare_embed(inputs, settings)
        self.batches.append((input_type, len(texts)))
        return EmbeddingResult(
            embeddings=[self._vector(t) for t in texts],
            inputs=texts,
            input_type=input_type,
            model_name=self.model_name,
            provider_name=self.system,
        )

    def _vector(self, text: str) -> list[float]:
        vector = [0.01] * self._dimensions  # never a zero vector
        for word in re.findall(r"\w+", text.lower()):
            vector[zlib.crc32(word.encode()) % self._dimensions] += 1
        return vector
