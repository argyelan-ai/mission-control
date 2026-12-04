import uuid
from datetime import datetime
from app.utils import utcnow
from typing import Any

from sqlalchemy import JSON, DateTime, text
from sqlmodel import Column, Field, SQLModel


class ContentPipeline(SQLModel, table=True):
    """Content pipeline: multi-stage content creation (blog, social, etc.)."""
    __tablename__ = "content_pipelines"

    id: uuid.UUID = Field(default_factory=uuid.uuid4, primary_key=True)
    board_id: uuid.UUID = Field(foreign_key="boards.id", index=True)
    project_id: uuid.UUID | None = Field(default=None, foreign_key="projects.id", nullable=True)

    title: str
    content_type: str = "blog"  # blog|social|newsletter|video|docs|linkedin_video
    status: str = "idea"  # idea|research|writing|review|approved|published|script|design|render_draft|render_final|post_ready
    brief: str | None = None  # What should be written

    # Content fields
    research_summary: str | None = None  # research result
    draft_content: str | None = None  # current draft
    review_notes: str | None = None  # review feedback
    final_content: str | None = None  # final content

    # Research reference (optional: link to a research session)
    research_id: uuid.UUID | None = Field(default=None, nullable=True)

    # Agent assignments (per stage)
    research_agent_id: uuid.UUID | None = Field(
        default=None, foreign_key="agents.id", nullable=True
    )
    writing_agent_id: uuid.UUID | None = Field(
        default=None, foreign_key="agents.id", nullable=True
    )
    review_agent_id: uuid.UUID | None = Field(
        default=None, foreign_key="agents.id", nullable=True
    )

    # Discord Channels (JSON: {"research": "channel_id", "writing": "...", ...})
    discord_channels: dict[str, Any] | None = Field(
        default=None, sa_column=Column(JSON, nullable=True)
    )

    # Publishing
    published_url: str | None = None
    published_platform: str | None = None  # linkedin|twitter|blog|medium|etc
    published_at: datetime | None = Field(
        default=None, sa_column=Column(DateTime(timezone=True), nullable=True)
    )

    # Source fields (filled by the retired news vertical; kept nullable, the
    # rss_source_id FK column went with news_sources in migration 0206)
    source_url: str | None = None  # Original article URL
    source_name: str | None = None  # e.g., "TechCrunch", "arXiv"
    ai_score: float | None = None  # 0-10 post-worthiness score
    ai_tags: dict[str, Any] | None = Field(
        default=None, sa_column=Column(JSON, nullable=True)
    )

    # LinkedIn Video Fields
    script_md: str | None = None  # the written script (Markdown)
    design_md_path: str | None = None  # path to the DESIGN.md file
    video_draft_path: str | None = None  # path to the draft video (MP4)
    video_final_path: str | None = None  # path to the final video (MP4)
    linkedin_post_text: str | None = None  # the LinkedIn post text
    linkedin_posted_url: str | None = None  # URL of the posted LinkedIn post
    linkedin_credential_id: uuid.UUID | None = Field(
        default=None, foreign_key="credentials.id", nullable=True
    )

    # Viral-Shorts Pipeline (migration 0105). pipeline_kind discriminates rows:
    #   "article" (default, existing behavior) vs "viral_short" (new pipeline).
    # viral_metadata schema: { hook_used, dimensions_snapshot, voice_id, soul_id,
    #   render_specs, news_article_id, trend_signal_ids[] }
    # captions_per_platform: { tiktok: str, youtube_shorts: str, linkedin: str,
    #   hashtags: str[] }
    pipeline_kind: str = Field(default="article", index=True)  # article|viral_short
    auto_publish: bool = Field(default=False)
    mp4_path: str | None = None  # Final 9:16 MP4 path on host (under deliverables/)
    viral_metadata: dict[str, Any] | None = Field(
        default=None, sa_column=Column(JSON, nullable=True)
    )
    captions_per_platform: dict[str, Any] | None = Field(
        default=None, sa_column=Column(JSON, nullable=True)
    )

    created_at: datetime = Field(
        default_factory=utcnow,
        sa_column=Column(DateTime(timezone=True), server_default=text("NOW()")),
    )
    updated_at: datetime = Field(
        default_factory=utcnow,
        sa_column=Column(DateTime(timezone=True), server_default=text("NOW()"), onupdate=utcnow),
    )
