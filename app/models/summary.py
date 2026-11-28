from datetime import datetime, timezone
from sqlalchemy import JSON, Column, Integer, ForeignKey, Text, DateTime, Boolean
from sqlalchemy.orm import relationship
from app.models.base import Base


class Summary(Base):
    __tablename__ = "summaries"
    id = Column(Integer, primary_key=True)
    pull_request_id = Column(Integer, ForeignKey("pull_requests.id", ondelete="CASCADE"), nullable=False)
    summary_text = Column(Text, nullable=False)
    is_resume_worthy = Column(Boolean, default=False, nullable=False)
    user_notes = Column(Text, nullable=True)  # written by the user only
    # When the user last saved user_notes in the app. NULL means the notes
    # predate this column: rows summarized before ai_tip existed got the
    # model's coaching pre-filled here, so tailoring ignores notes until the
    # user saves them (otherwise AI examples like "eliminated 100% of 504s"
    # would be treated as the engineer's own facts).
    notes_updated_at = Column(DateTime(timezone=True), nullable=True)
    # The model's suggestion for strengthening the summary, usually a question
    # about a missing fact. Kept apart from user_notes so the user's box
    # starts empty and AI text is never mistaken for the user's own.
    ai_tip = Column(Text, nullable=True)
    # Structured facts extracted from the PR (see FACTS_SCHEMA in
    # scripts/summarize.py) and the extraction version that produced them.
    # NULL version = summarized before facts existed; sync re-extracts it.
    facts = Column(JSON, nullable=True)
    facts_version = Column(Integer, nullable=True)
    # Set by the user to keep a PR out of tailored bullets (trivial or
    # confidential work).
    excluded = Column(Boolean, nullable=False, default=False, server_default="false")
    generated_at = Column(DateTime(timezone=True), default=lambda: datetime.now(timezone.utc), nullable=False)

    pull_request = relationship("PullRequest", back_populates="summaries")
