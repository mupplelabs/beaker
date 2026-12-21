from __future__ import annotations

from pydantic import BaseModel


class LiteratureAttributes(BaseModel):
    isbn: str | None = None
    author: str | None = None
    publisher: str | None = None
    year: str | None = None
    pages: int | None = None
    language: str | None = None
    cover_url: str | None = None
    short_description: str | None = None
    summary: str | None = None
    toc_url: str | None = None
