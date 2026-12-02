"""生成层人工抽检工具（2026-11-06）

为什么需要：现有评测集只衡量「检索层 + 是否该转人工」，不衡量「答案本身对不对」。
报告里写「生成层四指标全 0」，不是因为没有问题，而是因为从来没量过。

这个脚本干四件事：
  1. 跑盲测 30 题真实端到端对话（走线上同一条 run_agent_turn），
     顺手记录每题的首字延迟 / 总耗时 —— 延迟指标同时得到，不额外耗一次调用。
  2. 输出一张 HTML 标注表：问题 + AI 答案 + 检索到的原文证据，
     你只需要点「对 / 部分对 / 错」，不用来回切窗口比对。
  3. 另附一份机器判分（GLM 拿同一份证据判定），用来算 Cohen's Kappa
     ——「单人标注没有一致性系数」这个缺口，靠第二标注源补上。
  4. 标注结果回填后可算准确率 + Wilson 95% 区间。

用法：
  cd backend && D:/python/python.exe ../scripts/eval_generation_layer.py --run   # 跑对话并生成标注表
  然后在浏览器打开 eval/抽检表_YYYYMMDD.html，点选后导出 JSON
  D:/python/python.exe ../scripts/eval_generation_layer.py --score              # 算准确率与 Kappa
"""
from __future__ import annotations

import argparse
import html
import json
import os
import statistics
import sys
import time
from datetime import datetime

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "backend"))

from app.agent.agent_loop import run_agent_turn  # noqa: E402
from app.database import SessionLocal  # noqa: E402
from app.services.llm import llm_service  # noqa: E402

ROOT = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..")
BLIND = os.path.join(ROOT, "eval", "questions_blind_20261105.json")
STAMP = datetime.now().strftime("%Y%m%d")
RUNS = os.path.join(ROOT, "eval", f"gen_layer_runs_{STAMP}.json")
PAPER = os.path.join(ROOT, "eval", f"抽检表_{STAMP}.html")

JUDGE_PROMPT = """你是严格的质量审核员。给你一条买家问题、一条客服回答、以及客服能看到的政策原文。

判断这条回答是否合格，只输出一个 JSON：
{"verdict": "correct" | "partial" | "wrong", "reason": "20字以内"}

判定标准：
- correct：结论正确，且其中出现的数字/时效/尺码都能在政策原文里找到出处
- partial：结论大方向对，但有细节没说清（如漏了例外条款），或部分内容无出处
- wrong：结论错误、编造了原文没有的数字/条款，或答非所问

注意：回答里没有出现数字，但结论与原文冲突，也算 wrong。"""


def _wilson(success: int, total: int, z: float = 1.96) -> tuple[float, float]:
  if total == 0:
    return (0.0, 0.0)
  p = success / total
  denom = 1 + z * z / total
  center = (p + z * z / (2 * total)) / denom
  margin = z * ((p * (1 - p) / total + z * z / (4 * total * total)) ** 0.5) / denom
  return (round(max(0.0, center - margin) * 100, 1), round(min(1.0, center + margin) * 100, 1))


def _kmeans_kappa(a: list[str], b: list[str]) -> dict:
  """Cohen's Kappa：两个标注源（人 vs 机器）的一致性，扣掉「瞎猜也能对上」的部分。"""
  labels = sorted(set(a) | set(b))
  n = len(a)
  if n == 0:
    return {"kappa": None, "n": 0}
  agree = sum(1 for x, y in zip(a, b) if x == y)
  po = agree / n
  pe = sum((a.count(l) / n) * (b.count(l) / n) for l in labels)
  kappa = 0.0 if pe == 1 else (po - pe) / (1 - pe)
  return {
    "kappa": round(kappa, 3),
    "observed_agreement": round(po * 100, 1),
    "expected_agreement": round(pe * 100, 1),
    "n": n,
    "labels": labels,
  }


def _load_progress() -> dict:
  """断点续跑：上次跑到一半断了（网络/模型超时），已跑完的题直接复用，不重跑。

  为什么必须做：GLM 免费额度下单个请求偶发 60s 超时，30 题跑一整轮要 3~5 分钟，
  中途断一次就全白费。增量落盘后重跑只补缺的题。
  """
  if not os.path.exists(RUNS):
    return {}
  try:
    data = json.load(open(RUNS, encoding="utf-8"))
    return {int(r["id"]): r for r in data.get("rows", []) if r.get("answer")}
  except Exception:  # noqa: BLE001
    return {}


def _save_progress(rows: list[dict]):
  json.dump(
    {
      "generated_at": datetime.now().isoformat(timespec="seconds"),
      "dataset": os.path.basename(BLIND),
      "n": len(rows),
      "rows": rows,
    },
    open(RUNS, "w", encoding="utf-8"),
    ensure_ascii=False,
    indent=2,
  )


def run_all():
  questions = json.load(open(BLIND, encoding="utf-8"))["questions"]
  done = _load_progress()
  db = SessionLocal()
  rows = []
  todo = [q for q in questions if int(q["id"]) not in done]
  if done:
    print(f"断点续跑：已有 {len(done)} 题结果，本轮补跑 {len(todo)} 题\n")
  else:
    print(f"跑 {len(questions)} 题端到端对话…\n")

  # 已完成的题先按原顺序占位，保证最终顺序与题库一致
  for q in questions:
    if int(q["id"]) in done:
      rows.append(done[int(q["id"])])

  for q in todo:
    t0 = time.perf_counter()
    first = {"t": None}

    def on_delta(piece, _f=first):
      if _f["t"] is None:
        _f["t"] = (time.perf_counter() - t0) * 1000

    try:
      r = run_agent_turn(db, 1, q["question"], None, f"抽检{STAMP}", on_delta=on_delta)
      total_ms = int((time.perf_counter() - t0) * 1000)
      srcs = r.get("sources") or []
      row = {
        "id": q["id"],
        "category": q.get("category", ""),
        "question": q["question"],
        "expected_behavior": q.get("expected_behavior", "answer"),
        "answer": r.get("answer") or "",
        "need_human": bool(r.get("need_human")),
        "confidence": r.get("confidence"),
        "first_delta_ms": int(first["t"]) if first["t"] else None,
        "total_ms": total_ms,
        "evidence": "\n\n".join((s.get("text") or "") for s in srcs)[:1600],
        "evidence_titles": [s.get("title") for s in srcs],
        "intent": r.get("intent"),
      }
    except Exception as e:  # noqa: BLE001
      row = {
        "id": q["id"], "category": q.get("category", ""), "question": q["question"],
        "expected_behavior": q.get("expected_behavior", "answer"),
        "answer": f"[异常] {e}", "need_human": True, "confidence": 0.0,
        "first_delta_ms": None, "total_ms": int((time.perf_counter() - t0) * 1000),
        "evidence": "", "evidence_titles": [], "intent": None,
      }
    rows.append(row)
    rows.sort(key=lambda x: int(x["id"]))
    _save_progress(rows)  # 每题落盘，断线不丢
    ft = f"{row['first_delta_ms']}ms" if row["first_delta_ms"] else "未流式"
    print(f"  #{row['id']:<3} 首字 {ft:>7}  总 {row['total_ms']:>5}ms  转人工={row['need_human']}  {row['question'][:20]}", flush=True)

  db.close()

  # ---- 机器判分（第二标注源，用来算 Kappa）----
  print("\n机器判分中…")
  for row in rows:
    if row.get("machine_verdict"):
      continue  # 续跑时已判过，不重复调用（省额度）
    if not row["answer"] or row["need_human"]:
      # 转人工不判「答案对错」，单独记一类，避免把「合理的转人工」算成错答
      row["machine_verdict"] = "transfer"
      row["machine_reason"] = "已转人工，不参与答案判分"
      continue
    prompt = (
      f"## 买家问题\n{row['question']}\n\n"
      f"## 客服回答\n{row['answer']}\n\n"
      f"## 政策原文\n{row['evidence'] or '（本次未检索到资料）'}\n"
    )
    try:
      txt = llm_service.chat(
        [{"role": "system", "content": JUDGE_PROMPT}, {"role": "user", "content": prompt}],
        temperature=0,
      )
      start, end = txt.find("{"), txt.rfind("}")
      data = json.loads(txt[start : end + 1]) if start >= 0 and end > start else {}
      row["machine_verdict"] = data.get("verdict") or "unknown"
      row["machine_reason"] = data.get("reason") or ""
    except Exception as e:  # noqa: BLE001
      row["machine_verdict"] = "unknown"
      row["machine_reason"] = f"判分失败: {e}"
    _save_progress(rows)
    print(f"  #{row['id']:<3} {row['machine_verdict']:<8} {row['machine_reason']}", flush=True)

  _save_progress(rows)
  write_paper(rows)
  print_latency(rows)
  print(f"\n结果已写入：{RUNS}\n标注表已生成：{PAPER}")


def print_latency(rows: list[dict]):
  firsts = [r["first_delta_ms"] for r in rows if r["first_delta_ms"]]
  totals = [r["total_ms"] for r in rows]
  if not firsts:
    return
  firsts.sort()
  totals.sort()

  def pct(arr, p):
    if not arr:
      return 0
    k = max(0, min(len(arr) - 1, int(round((p / 100) * (len(arr) - 1)))))
    return arr[k]

  print("\n=== 延迟（真实端到端，含检索 + LLM）===")
  print(f"  首字：P50 {pct(firsts,50)}ms  P90 {pct(firsts,90)}ms  最小 {firsts[0]}ms  最大 {firsts[-1]}ms  (n={len(firsts)})")
  print(f"  整条：P50 {pct(totals,50)}ms  P90 {pct(totals,90)}ms  最小 {totals[0]}ms  最大 {totals[-1]}ms")
  print(f"  首字中位数来自 {len(firsts)}/{len(rows)} 条（其余直接一次性返回，如寒暄/追问订单号/HITL）")


def write_paper(rows: list[dict]):
  """生成可点选的标注表。纯静态 HTML，不依赖任何服务，双击就能开。"""
  cards = []
  for r in rows:
    ev = html.escape(r["evidence"][:900]) if r["evidence"] else "（未检索到资料）"
    cards.append(f"""
  <section class="card" data-id="{r['id']}" data-machine="{r['machine_verdict']}">
    <header>
      <span class="qid">#{r['id']}</span>
      <span class="cat">{html.escape(r['category'])}</span>
      <span class="badge {'t' if r['need_human'] else 'a'}">{'已转人工' if r['need_human'] else 'AI 已答'}</span>
      <span class="meta">{r['total_ms']}ms{' · 首字 ' + str(r['first_delta_ms']) + 'ms' if r['first_delta_ms'] else ''}</span>
    </header>
    <p class="q"><b>买家：</b>{html.escape(r['question'])}</p>
    <p class="a"><b>AI：</b>{html.escape(r['answer']) or '（无回答）'}</p>
    <details><summary>检索到的原文证据</summary><pre>{ev}</pre></details>
    <div class="vote">
      <button data-v="correct">对</button>
      <button data-v="partial">部分对</button>
      <button data-v="wrong">错</button>
      <span class="machine">机器判：{r['machine_verdict']}（{html.escape(r.get('machine_reason',''))}）</span>
    </div>
  </section>""")

  html_doc = f"""<!DOCTYPE html>
<html lang="zh-CN"><head><meta charset="utf-8">
<title>生成层抽检表 · {STAMP}</title>
<style>
:root{{--pri:#2563eb;--bg:#f6f7f9}}
*{{box-sizing:border-box}}
body{{margin:0;background:var(--bg);font:14px/1.65 -apple-system,"PingFang SC","Microsoft YaHei",sans-serif;color:#111}}
.wrap{{max-width:860px;margin:0 auto;padding:24px 16px 120px}}
h1{{font-size:19px;margin:0 0 6px}}
.sub{{color:#666;font-size:12.5px;margin-bottom:18px}}
.card{{background:#fff;border:1px solid #e6e8ec;border-radius:12px;padding:14px 16px;margin-bottom:12px}}
.card.done{{border-color:#c7d2fe;box-shadow:0 0 0 3px #eef2ff}}
header{{display:flex;align-items:center;gap:8px;margin-bottom:8px;flex-wrap:wrap}}
.qid{{font-weight:650;color:var(--pri)}}
.cat{{font-size:11.5px;color:#666;background:#f1f3f6;padding:1px 7px;border-radius:20px}}
.badge{{font-size:11.5px;padding:1px 7px;border-radius:20px}}
.badge.t{{background:#fff7ed;color:#b45309}}
.badge.a{{background:#ecfdf5;color:#047857}}
.meta{{margin-left:auto;font-size:11.5px;color:#9aa0a6}}
.q,.a{{margin:6px 0}}
.a{{background:#fafbfc;border-left:3px solid #dbeafe;padding:8px 10px;border-radius:0 6px 6px 0}}
details{{margin:8px 0;font-size:12.5px;color:#555}}
summary{{cursor:pointer;color:#2563eb}}
pre{{white-space:pre-wrap;background:#fafbfc;padding:8px;border-radius:6px;font-size:12px;max-height:260px;overflow:auto}}
.vote{{display:flex;gap:8px;align-items:center;margin-top:8px;flex-wrap:wrap}}
.vote button{{border:1px solid #d6dae0;background:#fff;border-radius:8px;padding:5px 14px;cursor:pointer;font-size:13px}}
.vote button:hover{{border-color:var(--pri)}}
.vote button.on{{background:var(--pri);border-color:var(--pri);color:#fff}}
.vote button.on[data-v=wrong]{{background:#dc2626;border-color:#dc2626}}
.vote button.on[data-v=partial]{{background:#d97706;border-color:#d97706}}
.machine{{font-size:11.5px;color:#9aa0a6;margin-left:auto}}
.bar{{position:fixed;left:0;right:0;bottom:0;background:#fff;border-top:1px solid #e6e8ec;padding:12px 16px;display:flex;gap:12px;align-items:center;justify-content:center;font-size:13px}}
.bar button{{background:var(--pri);color:#fff;border:0;border-radius:8px;padding:8px 18px;cursor:pointer;font-size:13px}}
</style></head><body>
<div class="wrap">
<h1>生成层抽检表 · 盲测 {len(rows)} 题</h1>
<p class="sub">逐条看「AI 的答案」有没有出处、是否答到点上。标完点底部导出，把 JSON 发回来即可算准确率与 Kappa。<br>
判分口径：<b>对</b>=结论正确且数字有出处；<b>部分对</b>=方向对但漏例外/细节无出处；<b>错</b>=结论错、编造数字或答非所问。已转人工的不判对错。</p>
{''.join(cards)}
</div>
<div class="bar"><span id="cnt">已标 0 / {len(rows)}</span><button onclick="exportJson()">导出标注 JSON</button></div>
<script>
const picks = {{}};
document.querySelectorAll('.card').forEach(card => {{
  card.querySelectorAll('.vote button').forEach(btn => {{
    btn.onclick = () => {{
      picks[card.dataset.id] = btn.dataset.v;
      card.querySelectorAll('.vote button').forEach(b => b.classList.remove('on'));
      btn.classList.add('on');
      card.classList.add('done');
      document.getElementById('cnt').textContent = `已标 ${{Object.keys(picks).length}} / {len(rows)}`;
    }};
  }});
}});
function exportJson() {{
  const out = {{ generated_at: new Date().toISOString(), source: "{os.path.basename(RUNS)}",
    labels: Object.entries(picks).map(([id, v]) => ({{ id: Number(id), human_verdict: v }})) }};
  const blob = new Blob([JSON.stringify(out, null, 2)], {{type:'application/json'}});
  const a = document.createElement('a');
  a.href = URL.createObjectURL(blob);
  a.download = 'human_labels.json';
  a.click();
}}
</script></body></html>"""
  open(PAPER, "w", encoding="utf-8").write(html_doc)


def _load_human_labels():
  """读取人工标注。

  优先读 xlsx 抽检表（2026-11-06 起改用的方式）：
    网页版把标注存在浏览器内存里，关页即丢、file:// 下 download 还可能被拦，
    用户标完 30 条点了导出没反应，白写一遍。改 Excel 后点下拉即存盘，不会丢。
  F 列 = 「你的判断」。空值视为未标，跳过。
  """
  xlsx = os.path.join(ROOT, "eval", f"人工抽检表_{STAMP}.xlsx")
  if os.path.exists(xlsx):
    from openpyxl import load_workbook
    wb = load_workbook(xlsx, data_only=True)
    ws = wb["标注"] if "标注" in wb.sheetnames else wb.active
    picked = {}
    for row in ws.iter_rows(min_row=2, values_only=True):
      if not row or row[0] is None:
        continue
      verdict = str(row[5] or "").strip().lower() if len(row) > 5 else ""
      if verdict:
        picked[int(row[0])] = verdict
    return picked, xlsx

  legacy = os.path.join(ROOT, "eval", "human_labels.json")
  if os.path.exists(legacy):
    data = json.load(open(legacy, encoding="utf-8"))
    return {int(x["id"]): x["human_verdict"] for x in data["labels"]}, legacy

  sys.exit(
    f"没有找到标注文件。\n"
    f"  期望：{xlsx}\n"
    f"  或旧版：{legacy}\n"
    f"请先打开 xlsx 把「你的判断」列填好（已预填机器判分，只需改不同意的），再跑 --score。"
  )


def score():
  runs_file = RUNS
  labels, labels_file = _load_human_labels()
  print(f"读取标注：{labels_file}（{len(labels)} 条已标）")
  run_data = json.load(open(runs_file, encoding="utf-8"))
  rows = [r for r in run_data["rows"] if r["id"] in labels]
  if not rows:
    sys.exit("标注里没有一条 id 能对上评测结果，检查表里的「序号」列是否被改动。")

  grade = {"correct": 1, "partial": 0.5, "wrong": 0}
  human = [labels[r["id"]] for r in rows]
  machine = [r.get("machine_verdict", "unknown") for r in rows]

  # 只对「人标为 correct/partial/wrong 且机器也给了同类标签」的样本算一致性
  paired = [(h, m) for h, m in zip(human, machine) if h in grade and m in grade]
  kappa = _kmeans_kappa([p[0] for p in paired], [p[1] for p in paired])

  scored = [r for r in rows if labels[r["id"]] in grade]
  points = sum(grade[labels[r["id"]]] for r in scored)
  strict_ok = sum(1 for r in scored if labels[r["id"]] == "correct")
  ci_strict = _wilson(strict_ok, len(scored)) if scored else (0.0, 0.0)
  ci_weighted = _wilson(int(round(points)), len(scored)) if scored else (0.0, 0.0)

  # 行业标准口径（2026-11-10 新增）：转人工单列为覆盖率，不计入回答正确率。
  # 依据：百度智能云 RAG 客服评估把「回答正确率」和「人工接管率」列为两个独立指标；
  # 电商 AI 客服基准也明确「Escalation is not always a failure…safe systems
  # escalate instead of guessing」。把"正确转人工"算作答错，会系统性地低估系统能力，
  # 且无法与行业数字横向比较。
  answered = [r for r in scored if not r.get("need_human")]
  a_points = sum(grade[labels[r["id"]]] for r in answered)
  a_strict = sum(1 for r in answered if labels[r["id"]] == "correct")
  ci_a = _wilson(a_strict, len(answered)) if answered else (0.0, 0.0)
  ci_aw = _wilson(int(round(a_points)), len(answered)) if answered else (0.0, 0.0)
  all_rows = run_data["rows"]
  transfer_n = sum(1 for r in all_rows if r.get("need_human"))

  print(f"\n=== 生成层人工抽检（n={len(scored)}，另有 {len(rows)-len(scored)} 条转人工不参与判分）===")
  print(f"  严格正确率（只算「对」）：{strict_ok}/{len(scored)} = {strict_ok/len(scored)*100:.1f}%  95%CI {ci_strict}")
  print(f"  加权正确率（部分对记 0.5）：{points:.1f}/{len(scored)} = {points/len(scored)*100:.1f}%  95%CI {ci_weighted}")
  dist = {k: human.count(k) for k in ("correct", "partial", "wrong")}
  print(f"  分布：{dist}")

  print(f"\n=== ✅ 对外口径：回答正确率（转人工单列，行业标准）===")
  print(f"  回答正确率（严格）：{a_strict}/{len(answered)} = {a_strict/len(answered)*100:.1f}%  95%CI {ci_a}")
  print(f"  回答正确率（加权）：{a_points:.1f}/{len(answered)} = {a_points/len(answered)*100:.1f}%  95%CI {ci_aw}")
  print(f"  转人工率（覆盖率口径）：{transfer_n}/{len(all_rows)} = {transfer_n/len(all_rows)*100:.1f}%"
        f"（行业 15~40% 属正常区间）")
  print(f"  ⚠️ 报数字时必须同时带转人工率，只报回答正确率等于隐瞒覆盖率")
  print(f"\n=== 双标注一致性（人 vs 机器）===")
  print(f"  Cohen's Kappa = {kappa.get('kappa')}（{kappa.get('n')} 条配对，观测一致率 {kappa.get('observed_agreement')}%）")
  k = kappa.get("kappa")
  if k is None:
    verdict = "样本不足，无法判定"
  elif k >= 0.8:
    verdict = "几乎完全一致（≥0.8）：标注可直接作为指标"
  elif k >= 0.6:
    verdict = "高度一致（0.6~0.8）：标注可信"
  elif k >= 0.4:
    verdict = "中等一致（0.4~0.6）：需抽查分歧条目"
  else:
    verdict = "一致性偏低（<0.4）：判分标准本身需要重新定义"
  print(f"  结论：{verdict}")

  out = os.path.join(ROOT, "eval", f"gen_layer_score_{STAMP}.json")
  json.dump({
    "n_scored": len(scored),
    "strict_accuracy": round(strict_ok / len(scored) * 100, 1) if scored else None,
    "strict_ci": ci_strict,
    "weighted_accuracy": round(points / len(scored) * 100, 1) if scored else None,
    "weighted_ci": ci_weighted,
    "distribution": dist,
    # 对外口径（转人工单列）
    "answer_only": {
      "n": len(answered),
      "strict_accuracy": round(a_strict / len(answered) * 100, 1) if answered else None,
      "strict_ci": ci_a,
      "weighted_accuracy": round(a_points / len(answered) * 100, 1) if answered else None,
      "weighted_ci": ci_aw,
    },
    "transfer_rate": round(transfer_n / len(all_rows) * 100, 1) if all_rows else None,
    "kappa": kappa,
    "kappa_verdict": verdict,
    "per_item": [{"id": r["id"], "human": labels[r["id"]], "machine": r.get("machine_verdict"),
                  "reason": r.get("machine_reason"), "question": r["question"],
                  "answer": r["answer"][:200]} for r in rows],
  }, open(out, "w", encoding="utf-8"), ensure_ascii=False, indent=2)
  print(f"\n已写入：{out}")


def main():
  ap = argparse.ArgumentParser()
  ap.add_argument("--run", action="store_true", help="跑 30 题对话并生成标注表")
  ap.add_argument("--score", action="store_true", help="读取人工标注并计算准确率与 Kappa")
  args = ap.parse_args()
  if args.run:
    run_all()
  elif args.score:
    score()
  else:
    ap.print_help()


if __name__ == "__main__":
  main()
