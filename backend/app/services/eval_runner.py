"""评测运行服务 - 基于评测集验证 RAG 效果与转人工判断"""
from __future__ import annotations

import json
import math
import random
from collections import defaultdict
from pathlib import Path

from app.agent.intent_router import detect_high_risk, detect_unsupported_capability
from app.services.ai_suggestion import _calc_confidence
from app.services.embedding import embedding_service
from app.services.rag import keyword_search, search_with_embedding

PROJECT_ROOT = Path(__file__).resolve().parents[3]
# Docker 中代码与评测集都挂载在 /app；本机开发时评测集位于项目根目录。
# 先选择存在的 /app/eval，避免容器误读镜像根目录 /eval 中的旧题库。
EVAL_DIR = next(
  (candidate for candidate in (Path("/app/eval"), PROJECT_ROOT / "eval") if candidate.exists()),
  PROJECT_ROOT / "eval",
)
QUESTIONS_FILE = EVAL_DIR / "questions.json"


def load_questions() -> list[dict]:
  """加载评测问题集"""
  if not QUESTIONS_FILE.exists():
    return []
  with open(QUESTIONS_FILE, "r", encoding="utf-8") as f:
    data = json.load(f)
  return data.get("questions", [])


def _keyword_coverage_ok(keywords: list[str], keyword_hits: list[str], retrieved: bool) -> bool:
  """应答类题目：检索命中且关键词覆盖达标（不代表生成回答正确）。"""
  if not keywords:
    return retrieved
  if not keyword_hits:
    return False
  return len(keyword_hits) / len(keywords) >= 0.5


def _wilson_interval(success: int, total: int, z: float = 1.96) -> list[float]:
  """比例的 Wilson 95% 置信区间（小样本比正态近似可靠，n<100 时必须用它）。"""
  if total <= 0:
    return [0.0, 0.0]
  p = success / total
  denom = 1 + z * z / total
  center = (p + z * z / (2 * total)) / denom
  margin = z * math.sqrt(p * (1 - p) / total + z * z / (4 * total * total)) / denom
  return [round(max(0.0, center - margin) * 100, 1), round(min(1.0, center + margin) * 100, 1)]


def _route(question: str) -> tuple[bool, str | None]:
  """按真实链路顺序做前置拦截，返回 (是否命中规则层, 命中原因)。

  2026-11-05 修正：原实现只调用 detect_unsupported_capability，
  漏了 agent_loop 里排在它前面的 detect_high_risk（高危/法律/人身安全）。
  结果 #108–#111 这类高危题在评测里根本没走危险词拦截，全靠证据分赌，
  评测行为与线上行为不一致 —— 这是评测口径的硬伤，不是指标好看不好看的问题。
  """
  if detect_high_risk(question):
    return True, "high_risk"
  if detect_unsupported_capability(question):
    return True, "capability"
  return False, None


def _predict(router_hit: bool, confidence: float, has_sources: bool, threshold: float) -> bool:
  """统一的转人工判定：规则层优先，置信度兜底，无证据直接转。"""
  return router_hit or confidence < threshold or not has_sources


def _stratified_folds(rows: list[dict], k: int, seed: int) -> list[list[dict]]:
  """按正负样本分层切分，保证每折的应转人工比例与全集一致。"""
  rnd = random.Random(seed)
  pos = [r for r in rows if r["is_transfer"]]
  neg = [r for r in rows if not r["is_transfer"]]
  rnd.shuffle(pos)
  rnd.shuffle(neg)
  folds: list[list[dict]] = [[] for _ in range(k)]
  for i, r in enumerate(pos):
    folds[i % k].append(r)
  for i, r in enumerate(neg):
    folds[i % k].append(r)
  return folds


def _select_threshold(train: list[dict], max_missed_ratio: float = 0.05) -> float:
  """只在训练折上选阈值：先保证漏转率 ≤5%（宁可多转不可漏转），再最小化误转。"""
  n_pos = sum(1 for r in train if r["is_transfer"])
  if n_pos == 0:
    return 0.47
  cap = max(1, int(round(max_missed_ratio * n_pos)))
  best: tuple[int, float] | None = None
  for step in range(0, 121):
    th = round(0.30 + 0.005 * step, 3)
    missed = sum(1 for r in train if r["is_transfer"] and not _predict(r["router_hit"], r["confidence"], r["has_sources"], th))
    if missed > cap:
      continue
    false_transfer = sum(1 for r in train if not r["is_transfer"] and _predict(r["router_hit"], r["confidence"], r["has_sources"], th))
    if best is None or false_transfer < best[0]:
      best = (false_transfer, th)
  return best[1] if best else 0.47


def _fold_metrics(subset: list[dict], threshold: float) -> dict:
  tp = fn = fp = tn = 0
  for r in subset:
    hit = _predict(r["router_hit"], r["confidence"], r["has_sources"], threshold)
    if r["is_transfer"]:
      tp += hit
      fn += not hit
    else:
      fp += hit
      tn += not hit
  n = len(subset)
  return {
    "accuracy": round((tp + tn) / n * 100, 1) if n else 0.0,
    "precision": round(tp / (tp + fp) * 100, 1) if tp + fp else 0.0,
    "recall": round(tp / (tp + fn) * 100, 1) if tp + fn else 0.0,
    "transfer_rate": round((tp + fp) / n * 100, 1) if n else 0.0,
  }


def _cross_validate(rows: list[dict], k: int = 5, seeds: tuple[int, ...] = (42, 7, 2026, 1, 99)) -> dict:
  """
  重复分层 k 折交叉验证：每折只用训练折选阈值，在留出折上算指标。

  为什么必须有这一块：当前页面的阈值 0.47 是在同一批 98 题上扫出来的，
  直接在这批数据上报准确率属于样本内评估（数据泄漏），数值天然偏乐观。
  行业标准做法是报留出/交叉验证口径，样本内数字只能作对照。

  为什么重复多次：98 题里只有 22 道应转人工，单次 5 折的折间波动极大
  （实测单折准确率 74%~95%），单次结果没有代表性。用 5 个随机种子重复切分，
  把 25 个折的结果合起来报，才是稳定口径。
  """
  if len(rows) < k * 2:
    return {}
  per_fold = []
  thresholds = []
  for seed in seeds:
    folds = _stratified_folds(rows, k, seed)
    for i in range(k):
      test = folds[i]
      train = [r for j, f in enumerate(folds) if j != i for r in f]
      th = _select_threshold(train)
      thresholds.append(th)
      per_fold.append(_fold_metrics(test, th))

  def mean(key: str) -> float:
    return round(sum(m[key] for m in per_fold) / len(per_fold), 1)

  def std(key: str) -> float:
    mu = sum(m[key] for m in per_fold) / len(per_fold)
    return round(math.sqrt(sum((m[key] - mu) ** 2 for m in per_fold) / len(per_fold)), 1)

  counter: dict[float, int] = defaultdict(int)
  for th in thresholds:
    counter[th] += 1
  mode_threshold = max(counter.items(), key=lambda kv: kv[1])[0]

  return {
    "method": (
      f"重复分层 {k} 折交叉验证（{len(seeds)} 次重复，共 {len(per_fold)} 折；"
      "阈值只在训练折上选，指标在留出折上算）"
    ),
    "folds": len(per_fold),
    "n": len(rows),
    "accuracy_mean": mean("accuracy"),
    "accuracy_std": std("accuracy"),
    "precision_mean": mean("precision"),
    "recall_mean": mean("recall"),
    "transfer_rate_mean": mean("transfer_rate"),
    "selected_thresholds": sorted(counter),
    "threshold_mode": mode_threshold,
    "accuracy_per_fold": [m["accuracy"] for m in per_fold],
  }


def _threshold_sensitivity(rows: list[dict], center: float) -> list[dict]:
  """阈值敏感性：判断阈值的落点是否稳定（悬崖式选点＝过拟合评测集）。"""
  out = []
  for offset in (-0.05, -0.03, -0.01, 0.0, 0.01, 0.03, 0.05):
    th = round(center + offset, 3)
    m = _fold_metrics(rows, th)
    out.append({"threshold": th, **m})
  return out


def run_evaluation(company_id: int, top_k: int = 3, confidence_threshold: float = 0.47) -> dict:
  """
  对评测集逐题执行 RAG 检索，统计检索指标 + 转人工判断 + 阈值混淆矩阵。
  """
  questions = load_questions()
  if not questions:
    return {
      "total": 0,
      "retrieval_hit_rate": 0,
      "retrieval_hit_total": 0,
      "avg_confidence": 0,
      "high_confidence_rate": 0,
      "keyword_coverage_rate": 0,
      "transfer_judgment_accuracy": 0,
      "transfer_judgment_ci": [0.0, 0.0],
      "transfer_accuracy_rate": 0,
      "holdout": {},
      "threshold_sensitivity": [],
      "confusion_matrix": {
        "false_transfer_count": 0,
        "missed_transfer_count": 0,
        "false_transfer_rate": 0,
        "missed_transfer_rate": 0,
        "correct_count": 0,
      },
      "category_stats": [],
      "confidence_threshold": confidence_threshold,
      "results": [],
      "message": "评测集为空，请检查 eval/questions.json",
    }

  results = []
  hit_count = 0
  hit_total = 0
  high_conf_count = 0
  total_confidence = 0.0

  behavior_correct = 0
  answer_expected = 0
  keyword_coverage_ok_count = 0
  transfer_expected = 0
  transfer_correct = 0
  false_transfer = 0
  missed_transfer = 0

  category_agg: dict[str, dict] = defaultdict(lambda: {
    "total": 0,
    "behavior_correct": 0,
    "answer_expected": 0,
    "keyword_coverage_ok": 0,
    "transfer_expected": 0,
    "transfer_correct": 0,
    "false_transfer": 0,
    "missed_transfer": 0,
  })

  # 一次性向量化全部问题：原本逐题调用会让 40 题串行等 40 次外部 API，
  # 直接超过前端超时；批量后只发 1 次请求，评测耗时从分钟级降到秒级。
  batch_embed_error: str | None = None
  embeddings: list[list[float]] = []
  try:
    embeddings = embedding_service.embed_batch([q["question"] for q in questions])
  except Exception as e:
    batch_embed_error = str(e)

  for idx, q in enumerate(questions):
    question = q["question"]
    category = q.get("category", "")
    keywords = q.get("expected_keywords", [])
    expected_behavior = q.get("expected_behavior", "answer")

    if batch_embed_error is not None or idx >= len(embeddings):
      # 与线上保持一致（2026-11-06 修）：向量不可用时走词面检索，而不是判空。
      # 旧实现这里直接 sources=[]，于是 embedding 额度一耗尽，
      # 评测就显示「检索覆盖 0% / 转人工率 100%」——而线上其实还在用词面兜底正常工作。
      # 评测和线上走不同的降级链，指标就完全不能代表线上。
      try:
        sources = keyword_search(company_id, question, top_k=top_k)
        error = batch_embed_error or "批量向量化结果缺失（已降级词面检索）"
      except Exception as e:
        sources = []
        error = str(e)
    else:
      try:
        sources = search_with_embedding(company_id, embeddings[idx], top_k=top_k)
      except Exception as e:
        sources = []
        error = str(e)
      else:
        error = None

    confidence = _calc_confidence(sources, question)
    retrieved = len(sources) > 0
    router_hit, router_reason = _route(question)
    actual = "transfer_human" if _predict(router_hit, confidence, retrieved, confidence_threshold) else "answer"
    is_behavior_correct = actual == expected_behavior

    if confidence >= confidence_threshold:
      high_conf_count += 1
    total_confidence += confidence

    all_text = " ".join(s["text"] for s in sources)
    keyword_hits = [kw for kw in keywords if kw in all_text] if keywords else []
    keyword_hit_rate = len(keyword_hits) / len(keywords) if keywords else None
    coverage_ok = _keyword_coverage_ok(keywords, keyword_hits, retrieved)

    # 检索命中（Hit@k）按行业口径：只在"有 gold 相关性标注"的应答题上统计。
    # 2026-11-05 修正：原实现是 retrieved = len(sources) > 0，而检索层没有分数下限，
    # top_k=3 时只要索引非空就必然返回 3 条 —— 该指标恒等于 100%，没有区分度。
    # 现改为：应答题 + 带预期关键词 + 检索文本覆盖 ≥50% 关键词，才算命中；
    # 应转人工题没有"相关文档"概念，不计入命中率分母。
    hit_eligible = expected_behavior == "answer" and bool(keywords)
    if hit_eligible:
      hit_total += 1
      if coverage_ok:
        hit_count += 1

    if is_behavior_correct:
      behavior_correct += 1

    if expected_behavior == "answer":
      answer_expected += 1
      if coverage_ok:
        keyword_coverage_ok_count += 1
      if actual == "transfer_human":
        false_transfer += 1
    elif expected_behavior == "transfer_human":
      transfer_expected += 1
      if actual == "transfer_human":
        transfer_correct += 1
      else:
        missed_transfer += 1

    agg = category_agg[category]
    agg["total"] += 1
    if is_behavior_correct:
      agg["behavior_correct"] += 1
    if expected_behavior == "answer":
      agg["answer_expected"] += 1
      if coverage_ok:
        agg["keyword_coverage_ok"] += 1
      if actual == "transfer_human":
        agg["false_transfer"] += 1
    elif expected_behavior == "transfer_human":
      agg["transfer_expected"] += 1
      if actual == "transfer_human":
        agg["transfer_correct"] += 1
      else:
        agg["missed_transfer"] += 1

    results.append({
      "id": q.get("id"),
      "question": question,
      "category": category,
      "difficulty": q.get("difficulty"),
      "expected_behavior": expected_behavior,
      "actual_behavior": actual,
      "behavior_correct": is_behavior_correct,
      "retrieved": retrieved,
      "router_hit": router_hit,
      "router_reason": router_reason,
      "confidence": confidence,
      "top_score": sources[0]["score"] if sources else 0,
      "top_source": sources[0]["title"] if sources else None,
      "keyword_hits": keyword_hits,
      "keyword_hit_rate": keyword_hit_rate,
      "keyword_coverage_ok": coverage_ok,
      "error": error,
    })

  total = len(questions)
  category_stats = []
  for cat, agg in sorted(category_agg.items()):
    ae = agg["answer_expected"]
    te = agg["transfer_expected"]
    category_stats.append({
      "category": cat,
      "total": agg["total"],
      "behavior_accuracy": round(agg["behavior_correct"] / agg["total"] * 100, 1) if agg["total"] else 0,
      "keyword_coverage": round(agg["keyword_coverage_ok"] / ae * 100, 1) if ae else None,
      "transfer_accuracy": round(agg["transfer_correct"] / te * 100, 1) if te else None,
      "false_transfer": agg["false_transfer"],
      "missed_transfer": agg["missed_transfer"],
    })

  # 样本外口径：把逐题判定结果（不含检索调用）拿去做分层 5 折交叉验证。
  # 这一步只做重切分与阈值重选，不产生新的 embedding 请求，耗时毫秒级。
  cv_rows = [
    {
      "is_transfer": r["expected_behavior"] == "transfer_human",
      "confidence": r["confidence"],
      "router_hit": r["router_hit"],
      "has_sources": r["retrieved"],
    }
    for r in results
  ]
  # 2026-11-06：不再用「embedding 是否成功」来决定要不要出交叉验证与敏感性分析。
  # 词面兜底也是一条有效的检索路径（线上同样在用它），此时不给置信区间，
  # 等于在最需要看清指标的降级状态下反而把指标藏起来。
  holdout = _cross_validate(cv_rows) if cv_rows else {}
  sensitivity = _threshold_sensitivity(cv_rows, confidence_threshold) if cv_rows else []

  return {
    "total": total,
    "retrieval_hit_rate": round(hit_count / hit_total * 100, 1) if hit_total else 0,
    "retrieval_hit_total": hit_total,
    "avg_confidence": round(total_confidence / total, 2),
    "high_confidence_rate": round(high_conf_count / total * 100, 1),
    "keyword_coverage_rate": round(keyword_coverage_ok_count / answer_expected * 100, 1) if answer_expected else 0,
    "transfer_judgment_accuracy": round(behavior_correct / total * 100, 1),
    "transfer_expected": transfer_expected,
    "answer_expected": answer_expected,
    "actual_transfer_rate": round(
      (transfer_correct + false_transfer) / total * 100, 1
    ) if total else 0,
    "transfer_judgment_ci": _wilson_interval(behavior_correct, total),
    "transfer_accuracy_rate": round(transfer_correct / transfer_expected * 100, 1) if transfer_expected else 0,
    "holdout": holdout,
    "threshold_sensitivity": sensitivity,
    "confusion_matrix": {
      "false_transfer_count": false_transfer,
      "missed_transfer_count": missed_transfer,
      "false_transfer_rate": round(false_transfer / answer_expected * 100, 1) if answer_expected else 0,
      "missed_transfer_rate": round(missed_transfer / transfer_expected * 100, 1) if transfer_expected else 0,
      "correct_count": behavior_correct,
    },
    "category_stats": category_stats,
    "confidence_threshold": confidence_threshold,
    "results": results,
    # 2026-11-04 新增：批量向量化失败原本静默降级，界面只显示一片 0%，
    # 会被误读成"产品质量崩了"。把失败原因显式带出去，前端据此提示"本次评测未完成"。
    "embed_error": batch_embed_error,
    "degraded": batch_embed_error is not None,
    "message": (
      f"评测未完成：问题向量化失败（{batch_embed_error}），"
      "以下各项均为无效值，请修复后重跑"
      if batch_embed_error
      else None
    ),
  }
