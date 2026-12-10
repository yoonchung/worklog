from sqlalchemy import Column, Integer, String, DateTime, ForeignKey, Text
from sqlalchemy.orm import relationship
from app.models.base import Base


class SyncLog(Base):
    __tablename__ = "sync_logs"
    id = Column(Integer, primary_key=True)
    repo_id = Column(Integer, ForeignKey("repositories.id", ondelete="CASCADE"), nullable=False)
    synced_at = Column(DateTime(timezone=True), nullable=False)  # when the run started
    finished_at = Column(DateTime(timezone=True), nullable=True)  # NULL while running
    prs_synced = Column(Integer, nullable=False, default=0)
    prs_skipped = Column(Integer, nullable=False, default=0)
    prs_total = Column(Integer, nullable=True)  # PRs this run had to summarize; NULL until known
    status = Column(String(20), nullable=False, default="success")  # running | success | error
    error_message = Column(Text, nullable=True)

    repository = relationship("Repository", back_populates="sync_logs")
