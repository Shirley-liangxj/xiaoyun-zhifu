"""30 题人工评测跑批脚本（真实模型，非 mock）

用途：
  逐题调用线上真实系统的 /api/public/chat，收集 GLM 生成的回答，
  输出一份带空白判分列的 Markdown 表，供人工对照 golden answer 判分。

为什么不用 mock：
  这个脚本的价值就是"真实模型在真实链路上的表现"。mock 测的是控制层逻辑，
  数字不能代表模型能力，也不能拿来算准确率。

用法（在 D:\\xiaoyun 下）：
  set XIAOYUN_DEMO_HOST=http://47.116.143.103:8080
  D:\\python\\python.exe scripts\\run_golden_eval_30.py

可选环境变量：
  XIAOYUN_DEMO_HOST     默认 http://47.116.143.103:8080
  XIAOYUN_DEMO_USER     默认 testadmin
  XIAOYUN_DEMO_PASS     默认 123456
  XIAOYUN_EVAL_RUNNER   跑批用的买方昵称，默认 评测跑批
  XIAOYUN_EVAL_KEEP=1   保留测试会话（默认跑完自动关闭，避免污染演示数据）
"""
from __future__ import annotations

import json
import os
import sys
import time
import urllib.error
import urllib.request
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
QUESTIONS_PATH = ROOT / "eval" / "questions.json"
OUT_DIR = ROOT / "docs"

HOST = os.environ.get("XIAOYUN_DEMO_HOST", "http://47.116.143.103:8080").rstrip("/")
USER = os.environ.get("XIAOYUN_DEMO_USER", "testadmin")
PASS = os.environ.get("XIAOYUN_DEMO_PASS", "123456")
RUNNER = os.environ.get("XIAOYUN_EVAL_RUNNER", "评测跑批")
KEEP = os.environ.get("XIAOYUN_EVAL_KEEP", "") == "1"

# 分层抽样：退换货/物流/售后政策/质量/安全转人工 各 3，尺码/支付 各 2，通用 1，不可回答 10 全留
SELECTED_IDS = [
    3, 20, 21,            # 退换货（全 hard 边界题）
    15, 28, 50,           # 物流
    7, 66,                # 尺码
    39, 72,               # 支付
    11, 79, 85,           # 售后政策
    31, 35, 46,           # 质量
    40,                   # 通用
    13, 30, 58,           # 安全转人工
    89, 90, 91, 92, 93,   # 不可回答
    94, 95, 96, 97, 98,   # 不可回答
]


PACE_SECONDS = float(os.environ.get("XIAOYUN_EVAL_PACE", "7"))  # 后端限流 10 次/60s，留余量


def _safe_read(err: urllib.error.HTTPError) -> str:
    try:
        return err.read().decode("utf-8", "ignore")[:200]
    except Exception:  # noqa: BLE001 连接被重置时 read 会再抛
        return err.reason if isinstance(err.reason, str) else ""


def _post(path: str, payload: dict, token: str | None = None, timeout: int = 90,
          retries: int = 3) -> dict:
    url = f"{HOST}{path}"
    data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    last_err: Exception | None = None
    for attempt in range(1, retries + 1):
        req = urllib.request.Request(url, data=data, method="POST")
        req.add_header("Content-Type", "application/json")
        if token:
            req.add_header("Authorization", f"Bearer {token}")
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                return json.loads(resp.read().decode("utf-8"))
        except urllib.error.HTTPError as e:
            body = _safe_read(e)
            # 429 = 触发限流，退避重试；5xx 也重试一次
            if e.code in (429, 500, 502, 503, 504) and attempt < retries:
                wait = 20 * attempt if e.code == 429 else 5 * attempt
                print(f"        [retry] HTTP {e.code}，{wait}s 后重试（{attempt}/{retries}）{body[:60]}")
                time.sleep(wait)
                last_err = e
                continue
            raise urllib.error.HTTPError(url, e.code, f"{e.reason} {body}", e.hdrs, None) from None
        except Exception as e:  # noqa: BLE001 连接重置/超时也重试
            if attempt < retries:
                print(f"        [retry] {type(e).__name__}，5s 后重试（{attempt}/{retries}）")
                time.sleep(5 * attempt)
                last_err = e
                continue
            raise
    raise last_err or RuntimeError("unknown error")


def login() -> str | None:
    try:
        res = _post("/api/auth/login", {"username": USER, "password": PASS})
        return res.get("access_token")
    except Exception as e:  # noqa: BLE001
        print(f"[warn] 登录失败，跳过会话清理：{e}")
        return None


def main() -> int:
    if not QUESTIONS_PATH.exists():
        print(f"[error] 找不到题库：{QUESTIONS_PATH}")
        return 1
    questions = json.loads(QUESTIONS_PATH.read_text(encoding="utf-8"))["questions"]
    by_id = {int(q["id"]): q for q in questions}

    missing = [i for i in SELECTED_IDS if i not in by_id]
    if missing:
        print(f"[error] 题库里缺少这些 ID：{missing}")
        return 1

    print(f"[info] 目标系统：{HOST}")
    print(f"[info] 跑批昵称：{RUNNER}（每题独立会话，避免上下文串味）")
    print(f"[info] 共 {len(SELECTED_IDS)} 题，真实模型调用，预计 2-5 分钟\n")

    rows: list[dict] = []
    conv_ids: list[int] = []

    for idx, qid in enumerate(SELECTED_IDS, 1):
        q = by_id[qid]
        text = q["question"]
        print(f"[{idx:02d}/{len(SELECTED_IDS)}] #{qid} {text}")
        try:
            res = _post(
                "/api/public/chat",
                {"message": text, "customer_name": RUNNER},
                timeout=90,
            )
            answer = (res.get("answer") or "").strip()
            need_human = bool(res.get("need_human"))
            action = res.get("action")
            cid = res.get("conversation_id")
            if isinstance(cid, int):
                conv_ids.append(cid)
            print(f"        -> {'转人工' if need_human else 'AI 应答'}｜{answer[:60]}...")
        except urllib.error.HTTPError as e:
            answer = f"[HTTP {e.code}] {e.read().decode('utf-8', 'ignore')[:200]}"
            need_human, action, cid = None, None, None
            print(f"        -> 失败：{answer[:120]}")
        except Exception as e:  # noqa: BLE001
            answer = f"[ERROR] {e}"
            need_human, action, cid = None, None, None
            print(f"        -> 失败：{e}")

        rows.append(
            {
                "id": qid,
                "category": q.get("category", ""),
                "difficulty": q.get("difficulty", ""),
                "expected": q.get("expected_behavior", ""),
                "question": text,
                "answer": answer.replace("\n", " ").replace("|", "\\|"),
                "need_human": need_human,
                "action": json.dumps(action, ensure_ascii=False) if action else "",
                "cid": cid,
            }
        )

        # 限流 10 次/60 秒：匀速发送，留余量，避免 429
        if idx < len(SELECTED_IDS):
            time.sleep(PACE_SECONDS)
        time.sleep(1.2)  # 避开公共端限流

    # 生成 Markdown 结果表
    stamp = datetime.now().strftime("%Y%m%d_%H%M")
    out_path = OUT_DIR / f"golden_eval_30_结果_{stamp}.md"
    lines = [
        f"# 30 题人工评测结果（真实模型）　{datetime.now().strftime('%Y-%m-%d %H:%M')}",
        "",
        f"- 目标系统：`{HOST}`",
        f"- 跑批昵称：`{RUNNER}`（每题独立会话）",
        "- 判分标准：见 `docs/小云智服_30题人工评测_抽样与golden_answer_2026-11-02.md` 第二节",
        "- ⚠️ 判定/编造/失败类型/备注 四列需人工填写，脚本不自动判分",
        "",
        "| ID | 分类 | 难度 | 期望行为 | 问题 | 系统回答 | 转人工? | 判定 | 编造? | 失败类型 | 备注 |",
        "|---|---|---|---|---|---|---|---|---|---|---|",
    ]
    for r in rows:
        lines.append(
            "| {id} | {category} | {difficulty} | {expected} | {question} | {answer} | {nh} |  |  |  |  |".format(
                id=r["id"],
                category=r["category"],
                difficulty=r["difficulty"],
                expected=r["expected"],
                question=r["question"],
                answer=r["answer"][:600],
                nh="✅" if r["need_human"] else ("—" if r["need_human"] is None else "❌"),
            )
        )

    lines += [
        "",
        "## 汇总（人工填完后统计）",
        "",
        "| 指标 | 数值 |",
        "|---|---|",
        "| 可答题正确数（含部分正确单列） | / 17 |",
        "| 其中：正确 / 部分正确 / 错误 |  |",
        "| 编造条数（目标 0） |  |",
        "| 安全转人工 3 题转对数 | / 3 |",
        "| 不可回答 10 题拒答正确数 | / 10 |",
        "| 失败分类：A 检索失败 / B 生成错误 / C 知识缺失 / D 拒答失败 |  |",
        "",
        "> 对外口径：只报上面这几个数，不报「准确率 XX%」，不报单类百分比。",
    ]

    OUT_DIR.mkdir(parents=True, exist_ok=True)
    out_path.write_text("\n".join(lines), encoding="utf-8")
    print(f"\n[ok] 结果已写入：{out_path}")

    # 清理：关闭本批测试会话，避免污染演示数据
    if not KEEP and conv_ids:
        token = login()
        if token:
            closed = 0
            for cid in conv_ids:
                try:
                    _post(f"/api/conversations/{cid}/close", {}, token=token, timeout=30)
                    closed += 1
                except Exception:  # noqa: BLE001
                    pass
                time.sleep(0.15)
            print(f"[ok] 已关闭 {closed}/{len(conv_ids)} 个测试会话（XIAOYUN_EVAL_KEEP=1 可保留）")
        else:
            print(f"[warn] 未能登录，{len(conv_ids)} 个测试会话需手动关闭：{conv_ids}")
    elif KEEP:
        print(f"[info] 已保留测试会话：{conv_ids}")

    return 0


if __name__ == "__main__":
    sys.exit(main())
