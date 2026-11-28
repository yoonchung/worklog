from datetime import datetime, timezone

from sqlalchemy import JSON, Column, DateTime, ForeignKey, Integer, String, Text
from sqlalchemy.orm import relationship

from app.models.base import Base


def _now():
    return datetime.now(timezone.utc)


class ResumeVersion(Base):
    """One tailored set of resume bullets, e.g. "Stripe, Backend".

    Generated in the background (see app/tailor.py): status is "running"
    until the bullets are written, then "success" or "error".
    """

    __tablename__ = "resume_versions"
    id = Column(Integer, primary_key=True)
    user_id = Column(Integer, ForeignKey("users.id", ondelete="CASCADE"), nullable=False, index=True)
    title = Column(String(200), nullable=False)
    preset = Column(String(40), nullable=True)  # a PRESETS key, or NULL for a pasted job description
    job_description = Column(Text, nullable=True)
    # The role's key requirements, as identified by the ranking step, e.g.
    # ["React frontend", "FastAPI + Postgres APIs", ...]. Each bullet names
    # the one it covers, so the page can show coverage and gaps.
    requirements = Column(JSON, nullable=True)
    status = Column(String(20), nullable=False, default="running")  # running | success | error
    error_message = Column(Text, nullable=True)
    created_at = Column(DateTime(timezone=True), default=_now, nullable=False)
    updated_at = Column(DateTime(timezone=True), default=_now, onupdate=_now, nullable=False)

    user = relationship("User", back_populates="resume_versions")
    bullets = relationship(
        "ResumeBullet",
        back_populates="version",
        cascade="all, delete-orphan",
        order_by="ResumeBullet.position",
    )


class ResumeBullet(Base):
    __tablename__ = "resume_bullets"
    id = Column(Integer, primary_key=True)
    version_id = Column(Integer, ForeignKey("resume_versions.id", ondelete="CASCADE"), nullable=False, index=True)
    position = Column(Integer, nullable=False)
    text = Column(Text, nullable=False)
    # What the model wrote, kept so an edited bullet can be reset (step 3).
    original_text = Column(Text, nullable=False)
    # pull_requests.id values the bullet was written from. Not a foreign key:
    # a PR can disappear (repo disconnected) while the saved bullet stays.
    source_pr_ids = Column(JSON, nullable=False, default=list)
    # Numbers or technology names in the text that don't appear in the source
    # PRs or the user's notes, e.g. ["504", "React"]. Shown as "check this" so
    # invented details get caught.
    unverified = Column(JSON, nullable=False, default=list)
    requirement = Column(String(200), nullable=True)  # one of the version's requirements

    version = relationship("ResumeVersion", back_populates="bullets")


class TailorRun(Base):
    """One generation (new version or regenerate), for per-user rate limits."""

    __tablename__ = "tailor_runs"
    id = Column(Integer, primary_key=True)
    user_id = Column(Integer, ForeignKey("users.id", ondelete="CASCADE"), nullable=False, index=True)
    # Kept after the version is deleted, so deleting doesn't reset the limit.
    version_id = Column(Integer, nullable=True)
    created_at = Column(DateTime(timezone=True), default=_now, nullable=False, index=True)
