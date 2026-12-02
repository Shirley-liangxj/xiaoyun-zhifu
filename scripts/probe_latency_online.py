"""线上延迟实测：非流式总耗时 + 流式首字耗时。

为什么要在线上测：
  之前脚本里写的 3.3~4.0s 是本地跑的，线上（服务器到方舟内网/同区域）明显更快，
  本地数字拿来当"产品延迟"报是错的。但也不能凭两三个样本就下定论，
  所以固定 10 题、报 P50/P90，口径与之前一致。

跑法：D:/python/python.exe scripts/probe_latency_online.py
"""
import json
import statistics
import time
import urllib.request

BASE = "http://47.116.143.103:8080/api/public"
BUYER = "延迟实测"

QUESTIONS = [
    "拍下多久发货呀",
    "满多少包邮",
    "非质量问题换货运费谁承担",
    "超过7天还能退吗",
    "拉链坏了怎么办",
    "退款退到银行卡要几天",
    "我160高50公斤选哪个码",
    "优惠券能叠加用吗",
    "可以开发票吗",
    "物流一周没更新了怎么办",
]


def pct(xs, p):
    xs = sorted(xs)
    if not xs:
        return None
    k = max(0, min(len(xs) - 1, int(round((p / 100) * (len(xs) - 1)))))
    return xs[k]


def chat(question):
    body = json.dumps({"message": question, "buyer_name": BUYER}).encode()
    req = urllib.request.Request(BASE + "/chat", data=body,
                                 headers={"Content-Type": "application/json"})
    t0 = time.perf_counter()
    with urllib.request.urlopen(req, timeout=120) as resp:
        raw = resp.read()
    total = (time.perf_counter() - t0) * 1000
    data = json.loads(raw)
    return total, data


def stream_first_token(question):
    body = json.dumps({"message": question, "buyer_name": BUYER}).encode()
    req = urllib.request.Request(BASE + "/chat/stream", data=body,
                                 headers={"Content-Type": "application/json",
                                          "Accept": "text/event-stream"})
    t0 = time.perf_counter()
    first = None
    with urllib.request.urlopen(req, timeout=120) as resp:
        for raw_line in resp:
            line = raw_line.decode("utf-8", "ignore").strip()
            if not line.startswith("data:"):
                continue
            payload = line[5:].strip()
            if payload in ("", "[DONE]"):
                continue
            try:
                evt = json.loads(payload)
            except json.JSONDecodeError:
                continue
            # 只有真正的正文字段才算首字；进度提示不算
            if first is None and (evt.get("delta") or evt.get("text") or evt.get("replace")):
                first = (time.perf_counter() - t0) * 1000
                break
    return first, (time.perf_counter() - t0) * 1000


def main():
    print(f"=== 非流式（n={len(QUESTIONS)}）===")
    totals, human = [], []
    for q in QUESTIONS:
        try:
            total, data = chat(q)
        except Exception as e:  # noqa: BLE001
            print(f"  [skip] {q} -> {e}")
            continue
        totals.append(total)
        human.append(bool(data.get("need_human")))
        print(f"  {total:7.0f}ms  {'转人工' if data.get('need_human') else '直答  '}  {q}")
    if totals:
        print(f"\n  总耗时 P50={pct(totals,50):.0f}ms  P90={pct(totals,90):.0f}ms  "
              f"均值={statistics.mean(totals):.0f}ms  转人工 {sum(human)}/{len(totals)}")

    print(f"\n=== 流式首字（n={min(5,len(QUESTIONS))}）===")
    firsts = []
    for q in QUESTIONS[:5]:
        try:
            f, total = stream_first_token(q)
        except Exception as e:  # noqa: BLE001
            print(f"  [skip] {q} -> {e}")
            continue
        if f is None:
            print(f"  [无正文字段] {q}")
            continue
        firsts.append(f)
        print(f"  首字 {f:7.0f}ms  （读到首字后断开）  {q}")
    if firsts:
        print(f"\n  首字 P50={pct(firsts,50):.0f}ms  P90={pct(firsts,90):.0f}ms")


if __name__ == "__main__":
    main()
