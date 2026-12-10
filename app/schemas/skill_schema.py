from pydantic import BaseModel, Field, field_validator
from typing import List, Optional

from app.services.industry_codes import check_industry



class SkillCreate(BaseModel):
    canonical_name: str = Field(...)
    industry: str = Field(...)
    aliases: List[str] = Field(default_factory=list)
    category: Optional[str] = None

    @field_validator("industry")
    @classmethod
    def validate_industry(cls, v):
        return check_industry(v)

class SkillUpdate(BaseModel):
    canonical_name: Optional[str] = None
    industry: Optional[str] = None
    aliases: Optional[List[str]] = None
    category: Optional[str] = None

    @field_validator("industry")
    @classmethod
    def validate_industry(cls, v):
        return check_industry(v)
