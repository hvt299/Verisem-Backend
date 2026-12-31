from datetime import datetime
from enum import Enum
from typing import Annotated, List, Literal, Optional

from pydantic import BaseModel, Field, StringConstraints, field_validator


class BlogCategory(str, Enum):
    INTERVIEW = "interview"
    CV_WRITING = "cv_writing"
    CAREER_PATH = "career_path"
    HR_CORNER = "hr_corner"
    AI_TECH = "ai_tech"
    MARKET_INSIGHTS = "market_insights"


Tag = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=40)]
Point = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=300)]


class BlogCover(BaseModel):
    url: str = Field(..., max_length=1000, pattern=r"^(https://|/images/)")
    alt: str = Field("", max_length=200, description="Mô tả ảnh cho người không xem được ảnh")
    credit: str = Field("", max_length=200, description="Nguồn ảnh")


class BlogAuthor(BaseModel):
    name: str = Field("", max_length=100)
    role: str = Field("", max_length=100)
    bio: str = Field("", max_length=500)


class BlogSave(BaseModel):
    """The writing. Only the fields sent are changed; a draft may miss anything but the title."""
    title: Optional[str] = Field(None, min_length=1, max_length=160)
    slug: Optional[str] = Field(None, max_length=160, description="Bỏ trống: lấy theo tiêu đề. Khóa sau khi bài đã đăng")
    category: Optional[BlogCategory] = None
    target_audience: Literal["all", "applicant", "hr"] = "all"
    summary: str = Field("", max_length=400)
    content_html: str = Field("", max_length=200_000)
    cover: Optional[BlogCover] = None
    tags: List[Tag] = Field(default_factory=list, max_length=10)
    key_takeaways: List[Point] = Field(default_factory=list, max_length=8)
    author: BlogAuthor = Field(default_factory=BlogAuthor)
    is_featured: bool = False

    @field_validator("tags")
    @classmethod
    def once_each(cls, tags: list) -> list:
        return list({t.lower(): t for t in reversed(tags)}.values())[::-1]


class BlogAction(BaseModel):
    ids: List[str] = Field(..., min_length=1, max_length=100)
    action: Literal["publish", "draft", "archive", "delete", "restore"]
    at: Optional[datetime] = Field(None, description="publish: ngày giờ đăng, bỏ trống là đăng ngay")
