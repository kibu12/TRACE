"""Wire-independent boundaries. Adapters raise RetrievalError with static safe codes."""

from collections.abc import Iterator
from datetime import date
from typing import Annotated, Literal, Protocol

from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, JsonValue, PositiveInt

Text = Annotated[str, Field(min_length=1, pattern=r"\S")]


class RetrievalError(Exception):
    def __init__(self, code: str):
        super().__init__(code)
        self.code = code


class Record(BaseModel):
    model_config = ConfigDict(
        extra="forbid", frozen=True, strict=True, allow_inf_nan=False, hide_input_in_errors=True,
    )


class Paper(Record):
    provider: Text
    paper_id: Text
    title: Text
    doi: str | None = None
    abstract: str | None = None
    authors: list[str] = Field(default_factory=list)
    year: int | None = None
    venue: str | None = None
    url: str | None = None
    is_open_access: bool | None = None
    pdf_url: str | None = None
    retrieved_at: AwareDatetime
    raw: dict[str, JsonValue]


class LiteratureSource(Protocol):
    def search(
        self, query: str, *, limit: int,
        start_date: date | None = None, end_date: date | None = None,
    ) -> Iterator[Paper]: ...

    def paper(self, paper_id: str) -> Paper: ...


class EmbeddingSpec(Record):
    provider: Text
    model: Text
    digest: Text
    dimensions: Literal[768]
    preprocessing_version: Text
    index_version: Text


class Embedder(Protocol):
    @property
    def spec(self) -> EmbeddingSpec: ...

    def embed(self, texts: list[str]) -> list[list[float]]: ...


class Page(Record):
    number: PositiveInt
    raw: str
    normalized: str
    section: str | None = None


class Extraction(Record):
    parser_version: Text
    pages: list[Page]
    failures: list[str] = Field(default_factory=list)


class PDFProcessor(Protocol):
    def download(self, url: str) -> bytes: ...
    def extract(self, data: bytes) -> Extraction: ...


class DocumentStore(Protocol):
    def save(self, data: bytes) -> str: ...
    def read(self, key: str) -> bytes: ...
