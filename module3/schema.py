"""Pydantic models for Module 3 structured outputs."""

from pydantic import BaseModel, Field


class FitDecisionOutput(BaseModel):
    fit_score: int = Field(
        ge=0,
        le=5,
        description="Integer 0-5: how strong a fit this job is for the candidate.",
    )
    reasoning: str = Field(
        default="",
        description="Unstructured explanation: good fit, bad fit, gaps, preferences.",
    )
    highlighted_project_names: list[str] = Field(
        default_factory=list,
        description=(
            "Project names that exactly match ## headings in the candidate profile "
            "markdown; their write-ups ground the cover letter."
        ),
    )


class CoverLetterOutput(BaseModel):
    cover_letter: str = Field(
        description="Concise personalized cover letter (plain text or markdown).",
    )
