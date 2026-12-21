from __future__ import annotations

from pydantic import BaseModel, Field


class LiteratureAttributes(BaseModel):
    isbn: str | None = None
    author: str | None = None
    publisher: str | None = None
    year: str | None = None
    edition: str | None = None
    pages: int | None = None
    language: str | None = None
    cover_url: str | None = None
    short_description: str | None = None
    summary: str | None = None
    toc_url: str | None = None
    tags: list[str] = Field(default_factory=list)


class BookEnrichment(BaseModel):
    """Structured output schema for Tier-4 LLM enrichment from scraped book pages."""

    title: str | None = None
    authors: list[str] = Field(default_factory=list)
    publisher: str | None = None
    year: str | None = None
    edition: str | None = None
    pages: int | None = None
    language: str | None = None
    short_description: str | None = None
    summary: str | None = None
