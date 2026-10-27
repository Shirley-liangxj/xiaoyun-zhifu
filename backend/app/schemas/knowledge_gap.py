"""知识缺口 Schema"""
from datetime import datetime
from typing import Optional

from pydantic import BaseModel, Field


class KnowledgeGapOut(BaseModel):
  """知识缺口输出"""
  id: int
  question: str
  hit_count: int
  status: str
  suggested_answer: Optional[str] = None
  knowledge_doc_id: Optional[int] = None
  resolution_version: int = 0
  last_error: Optional[str] = None
  resolved_at: Optional[datetime] = None
  last_confidence: Optional[float] = None
  created_at: datetime
  last_seen_at: datetime

  class Config:
    from_attributes = True


class KnowledgeGapResolve(BaseModel):
  """标记知识缺口已解决"""
  suggested_answer: str = Field(..., min_length=1)
  create_doc: bool = Field(default=True, description="是否写入知识库文档")


class KnowledgeGapBatchIgnore(BaseModel):
  """批量忽略知识缺口；gap_ids 为空时忽略全部待处理缺口"""
  gap_ids: list[int] = Field(default_factory=list, description="要忽略的缺口 ID 列表，空=全部待处理")


class KnowledgeGapResolveOut(KnowledgeGapOut):
  """解决知识缺口后的响应"""
