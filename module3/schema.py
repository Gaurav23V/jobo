"""Pydantic models for Module 3 structured outputs."""

from pydantic import BaseModel, Field


class FitDecisionOutput(BaseModel):
    # Field order matters: the model writes the fields in this order, so the score
    # comes after the reasoning it must follow. Scored first, a job could be saved
    # as 1 while its reasoning concluded 4.
    reasoning: str = Field(
        description="Unstructured explanation: good fit, bad fit, gaps, preferences.",
    )
    fit_score: int = Field(
        ge=0,
        le=5,
        description="Integer 0-5: how strong a fit this job is for the candidate. "
        "Must be the score the reasoning concludes.",
    )
    highlighted_project_names: list[str] = Field(
        default_factory=list,
        description=(
            "Project names that exactly match ## headings in the candidate profile "
            "markdown; their write-ups ground the cover letter."
        ),
    )
    location_restricted: bool = Field(
        default=False,
        description=(
            "True only when the posting says the candidate must live in, be based in or "
            "be authorized to work in another country or region (e.g. Remote - US, "
            "US-based, must be authorized to work in the US, no visa sponsorship, a US "
            "state list, US East or Europe, a required time zone). A US company, USD "
            "pay, US offices/benefits, overlap hours, or a bare board label 'USA' are "
            "NOT restrictions."
        ),
    )
    location_evidence: str = Field(
        default="",
        description=(
            "Short quote from the posting that states the location restriction, when "
            "location_restricted is true; empty otherwise."
        ),
    )


class CoverLetterOutput(BaseModel):
    cover_letter: str = Field(
        description="Concise personalized cover letter (plain text or markdown).",
    )


class CoverLetterCheckOutput(BaseModel):
    """The model's fact-check of one cover letter against the supplied sources."""

    supported: bool = Field(
        description=(
            "True only when every factual claim in the letter is supported by the "
            "candidate sources and job posting and no banned content is present."
        ),
    )
    problems: list[str] = Field(
        default_factory=list,
        description=(
            "One short sentence per problem, quoting the exact claim and saying what "
            "the sources state (or that they do not state it). Empty when supported."
        ),
    )
