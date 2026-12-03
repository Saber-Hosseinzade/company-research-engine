"""The research note returned for a question (spec R5). Model output is parsed into these models (S11).

M3 adds the citation validator and computed figures; M5 fills in the run metadata.
"""

from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field


class Citation(BaseModel):
    model_config = ConfigDict(extra="forbid")

    accession: str
    page: int = Field(ge=1)  # page index from app.extract, the citation key
    excerpt: str = Field(min_length=1)
    form: str | None = None  # filled in by the validator from the filing (R5)
    filing_date: str | None = None
    url: str | None = None  # EDGAR document URL, built in code from the filing (portfolio caller R9)


class Figure(BaseModel):
    model_config = ConfigDict(extra="forbid")

    value: str  # as printed, e.g. "130,497" or "$60.9 billion"; computed values formatted by code
    unit: str | None = None
    period: str | None = None  # source filing and its fiscal period, set by code (R9)
    computed: str | None = None  # e.g. "percent_change(f1, f2)" when code computed the value (R8)


class Claim(BaseModel):
    model_config = ConfigDict(extra="forbid")

    text: str
    citations: list[Citation] = Field(min_length=1)
    figures: list[Figure] = []


class RunMeta(BaseModel):
    """How the note was made (spec R5, R16): tokens and cost, never text."""

    model_config = ConfigDict(extra="forbid")

    model: str = ""
    prompt_version: str = ""
    prompt_tokens: int = 0
    completion_tokens: int = 0
    cost: float = 0.0
    embedding_tokens: int = 0
    seconds: float = 0.0
    drafts: int = 0
    parse_retries: int = 0
    retrieved: list[tuple[str, int]] = []  # (accession, page) given to the draft step, best first


class Note(BaseModel):
    model_config = ConfigDict(extra="forbid")

    status: Literal["answered", "not_found"]
    summary: str = ""
    claims: list[Claim] = []
    disclaimer: str = ""
    dropped: dict[str, int] = {}  # claims removed by the validator, by reason (R6)
    run: RunMeta | None = None
    schema_version: Literal["1"] = "1"  # bumped only by a breaking change for callers (portfolio caller R10)


# --- Schema version 3 (XBRL spec R2-R4): its own models, so versions 1 and 2 stay byte-identical. ---


class PageCitation(Citation):
    """A filing page, as in version 1, tagged with its kind."""

    kind: Literal["page"] = "page"


class XbrlCitation(BaseModel):
    """An XBRL fact from SEC's companyfacts data, built in code (R2)."""

    model_config = ConfigDict(extra="forbid")

    kind: Literal["xbrl"] = "xbrl"
    accession: str
    form: str
    filing_date: str
    url: str  # the filing's index page on sec.gov
    concept: str  # e.g. "us-gaap:NetIncomeLoss"
    period_start: str | None  # None for a balance-sheet date
    period_end: str
    value: str  # the reported number, unscaled, as SEC gives it
    unit: str  # e.g. "USD", "USD/shares", "shares"
    page: None = None
    excerpt: None = None


CitationV3 = Annotated[PageCitation | XbrlCitation, Field(discriminator="kind")]


class FigureV3(Figure):
    note: str | None = None  # set by code when SEC holds an earlier different value for the period (R4, R16)


class ClaimV3(BaseModel):
    model_config = ConfigDict(extra="forbid")

    text: str
    citations: list[CitationV3] = Field(min_length=1)
    figures: list[FigureV3] = []


def claim_v3(claim: Claim) -> ClaimV3:
    """A text-path claim in version 3 shape: the same content, citations tagged as pages."""
    return ClaimV3(
        text=claim.text,
        citations=[PageCitation(**c.model_dump()) for c in claim.citations],
        figures=[FigureV3(**f.model_dump()) for f in claim.figures],
    )
