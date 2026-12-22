from typing import Any, Optional

from pydantic import BaseModel, Field, field_validator


class EnrichmentOutput(BaseModel):
    """One enriched posting: the top-level columns + the job facts for metadata_json."""

    company_name: Optional[str] = None
    job_title: Optional[str] = None
    location: Optional[str] = None
    date_released: Optional[str] = None
    job_metadata: dict[str, Any] = Field(default_factory=dict)

    @field_validator(
        "company_name",
        "job_title",
        "location",
        "date_released",
        mode="before",
    )
    @classmethod
    def empty_str_to_none(cls, v: Any) -> Any:
        if isinstance(v, str) and not v.strip():
            return None
        return v
