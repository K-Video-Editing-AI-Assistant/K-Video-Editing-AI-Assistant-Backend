"""Provider-independent generation contract and safe processing errors."""
from typing import Protocol, TypeVar
from pydantic import BaseModel

SchemaT = TypeVar("SchemaT", bound=BaseModel)


class AIProcessingError(RuntimeError):
    def __init__(self, message: str, *, retryable: bool = False):
        super().__init__(message)
        self.retryable = retryable


class StructuredGenerator(Protocol):
    def generate(self, prompt: str, schema: type[SchemaT], *, omit_array_bounds: bool = False) -> SchemaT: ...

    def close(self) -> None: ...
