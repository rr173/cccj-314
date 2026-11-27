"""Request models for the experiment gate API.

Only the stable visitor identifier, experiment key and permit token cross the
boundary.  No page views, clicks or other behavioural detail is accepted.
"""

from __future__ import annotations

from typing import Annotated

from pydantic import AliasChoices, BaseModel, ConfigDict, Field, field_validator, model_validator

MAX_TAGS = 50
MAX_TAG_LENGTH = 64
MAX_VARIANTS = 20
MAX_VARIANT_LENGTH = 100


def _clean_visitor_id(value: object) -> object:
    if isinstance(value, str):
        return value.strip()
    return value


def _normalize_tags(value: object) -> object:
    if value is None:
        return None
    if not isinstance(value, list):
        return value
    tags: set[str] = set()
    for item in value:
        if not isinstance(item, str):
            raise ValueError("tags must be strings")
        tag = item.strip()
        if not tag:
            raise ValueError("tags must not be blank")
        if len(tag) > MAX_TAG_LENGTH:
            raise ValueError(f"a tag must be at most {MAX_TAG_LENGTH} characters")
        tags.add(tag)
    if len(tags) > MAX_TAGS:
        raise ValueError(f"an experiment may have at most {MAX_TAGS} tags")
    # Tag order has no meaning; canonical ordering keeps payloads deterministic.
    return sorted(tags)


def _normalize_variants(value: object) -> object:
    if not isinstance(value, list):
        return value
    variants: list[str] = []
    seen: set[str] = set()
    for item in value:
        if not isinstance(item, str):
            raise ValueError("variants must be strings")
        variant = item.strip()
        if not variant:
            raise ValueError("variants must not be blank")
        if len(variant) > MAX_VARIANT_LENGTH:
            raise ValueError(f"a variant must be at most {MAX_VARIANT_LENGTH} characters")
        if variant in seen:
            raise ValueError("variants must be unique")
        seen.add(variant)
        variants.append(variant)
    return variants


VisitorId = Annotated[str, Field(min_length=1, max_length=200)]
ExperimentKey = Annotated[
    str,
    Field(min_length=1, max_length=80, pattern=r"^[A-Za-z0-9][A-Za-z0-9._:-]*$"),
]
PermitToken = Annotated[str, Field(min_length=1, max_length=512)]


class ClaimRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    visitor_id: VisitorId
    ttl_seconds: int | None = Field(default=None, ge=1, le=3600)

    _clean_visitor = field_validator("visitor_id", mode="before")(_clean_visitor_id)


class ConfirmRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    visitor_id: VisitorId
    permit_token: PermitToken

    _clean_visitor = field_validator("visitor_id", mode="before")(_clean_visitor_id)


class ExperimentCreate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    key: ExperimentKey
    name: str | None = Field(default=None, max_length=200)
    variants: list[str] = Field(min_length=1, max_length=MAX_VARIANTS)
    tags: list[str] = Field(default_factory=list)

    _key = field_validator("key", mode="before")(
        lambda value: value.strip() if isinstance(value, str) else value
    )
    _variants = field_validator("variants", mode="before")(_normalize_variants)
    _tags = field_validator("tags", mode="before")(_normalize_tags)

    @field_validator("name")
    @classmethod
    def _name_not_blank(cls, value: str | None) -> str | None:
        if value is None:
            return None
        value = value.strip()
        if not value:
            raise ValueError("name must not be blank")
        return value


class ExperimentUpdate(BaseModel):
    """Only presentation metadata and mutually-exclusive tags are editable.

    Candidate variants are fixed when the experiment is created.
    """

    model_config = ConfigDict(extra="forbid")

    name: str | None = Field(default=None, max_length=200)
    tags: list[str] | None = None

    _tags = field_validator("tags", mode="before")(_normalize_tags)

    @field_validator("name")
    @classmethod
    def _name_not_blank(cls, value: str | None) -> str | None:
        if value is None:
            return None
        value = value.strip()
        if not value:
            raise ValueError("name must not be blank")
        return value

    @model_validator(mode="after")
    def _at_least_one_editable_field(self) -> "ExperimentUpdate":
        provided = self.model_fields_set
        if not provided:
            raise ValueError("provide at least one of name or tags")
        if "name" in provided and self.name is None:
            raise ValueError("name must not be null")
        if "tags" in provided and self.tags is None:
            raise ValueError("tags must not be null")
        return self


class IdentityMergeRequest(BaseModel):
    """Admin request to fold two visitor ids into one identity group.

    ``source_visitor_id`` is the id being merged away; ``keep_visitor_id``
    names the group whose current primary id survives.  The identity system is
    responsible for deciding that the two ids are the same person -- this
    service only records the decision.
    """

    model_config = ConfigDict(extra="forbid")

    source_visitor_id: str = Field(
        min_length=1,
        max_length=200,
        validation_alias=AliasChoices(
            "source_visitor_id",
            "source_visitor",
            "source_id",
            "source",
            "from_visitor_id",
            "anonymous_id",
            "merged_visitor_id",
        ),
    )
    keep_visitor_id: str = Field(
        min_length=1,
        max_length=200,
        validation_alias=AliasChoices(
            "keep_visitor_id",
            "keep_visitor",
            "keep_id",
            "keep",
            "target_visitor_id",
            "target_id",
            "canonical_visitor_id",
            "primary_visitor_id",
        ),
    )

    _clean_source = field_validator("source_visitor_id", mode="before")(_clean_visitor_id)
    _clean_keep = field_validator("keep_visitor_id", mode="before")(_clean_visitor_id)

    @model_validator(mode="after")
    def _distinct_ids(self) -> "IdentityMergeRequest":
        if self.source_visitor_id == self.keep_visitor_id:
            raise ValueError("source_visitor_id and keep_visitor_id must differ")
        return self
