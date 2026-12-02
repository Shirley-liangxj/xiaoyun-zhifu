"""评测 Schema"""
from typing import Optional

from pydantic import BaseModel


class EvalQuestionResult(BaseModel):
  """单题评测结果"""
  id: Optional[int] = None
  question: str
  category: str
  difficulty: Optional[str] = None
  expected_behavior: Optional[str] = None
  actual_behavior: Optional[str] = None
  behavior_correct: Optional[bool] = None
  retrieved: bool
  router_hit: bool = False
  router_reason: Optional[str] = None
  confidence: float
  top_score: float
  top_source: Optional[str] = None
  keyword_hits: list[str] = []
  keyword_hit_rate: Optional[float] = None
  keyword_coverage_ok: Optional[bool] = None
  error: Optional[str] = None


class ConfusionMatrix(BaseModel):
  """阈值混淆矩阵（confidence_threshold 下行为预测）"""
  false_transfer_count: int
  missed_transfer_count: int
  false_transfer_rate: float
  missed_transfer_rate: float
  correct_count: int


class CategoryEvalStat(BaseModel):
  """分层评测统计"""
  category: str
  total: int
  behavior_accuracy: float
  keyword_coverage: Optional[float] = None
  transfer_accuracy: Optional[float] = None
  false_transfer: int = 0
  missed_transfer: int = 0


class HoldoutReport(BaseModel):
  """样本外（分层 k 折交叉验证）：阈值只在训练折上选，指标在留出折上算"""
  method: str
  folds: int
  n: int
  accuracy_mean: float
  accuracy_std: float
  precision_mean: float
  recall_mean: float
  transfer_rate_mean: float
  selected_thresholds: list[float] = []
  threshold_mode: float = 0.47
  accuracy_per_fold: list[float] = []


class ThresholdPoint(BaseModel):
  """阈值敏感性扫描的单点"""
  threshold: float
  accuracy: float
  precision: float
  recall: float
  transfer_rate: float


class EvalReport(BaseModel):
  """评测报告"""
  total: int
  retrieval_hit_rate: float
  retrieval_hit_total: int = 0
  avg_confidence: float
  high_confidence_rate: float
  keyword_coverage_rate: float = 0
  transfer_judgment_accuracy: float = 0
  transfer_expected: int = 0
  answer_expected: int = 0
  actual_transfer_rate: float = 0
  # Wilson 95% 置信区间：n=98 时点估计误差约 ±4pp，只报点估计不合规
  transfer_judgment_ci: list[float] = []
  transfer_accuracy_rate: float = 0
  confusion_matrix: ConfusionMatrix
  category_stats: list[CategoryEvalStat] = []
  confidence_threshold: float = 0.47
  results: list[EvalQuestionResult]
  message: Optional[str] = None
  # 2026-11-05 修正：这两个字段之前在 service 里返回、但 schema 没有声明，
  # response_model 会把它们静默丢掉，前端拿不到 degraded 就永远不报错。
  embed_error: Optional[str] = None
  degraded: bool = False
  # 2026-11-05 新增：样本外验证与阈值稳定性。页面上所有"样本内"指标都因阈值
  # 在同一批题上扫出而偏乐观，必须同时给出可外推口径。
  holdout: Optional[HoldoutReport] = None
  threshold_sensitivity: list[ThresholdPoint] = []
