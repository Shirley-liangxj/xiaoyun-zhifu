"""事实锚点守卫（Fact Anchor Guard）

问题背景（2026-11-02 30 题人工判分结论）：
    4 条编造全部是"数值类"——尺码答 S 应为 M、腰围答 68-72 应为 70-74、
    运费险答 1-3 个工作日应为 3-5 个工作日、退款金额答"按原价"而资料写"按实付"。
    共同点：资料就在提示词里，模型却用常识顶替了原文（业界称 Evidence Override）。

为什么不在 prompt 里加一句"不要编造"就能解决：
    prompt 是软约束，模型"知道"要求仍会违反；这里要的是**生成之后的硬校验**——
    把答案里的数值/规格/结论逐项拿回原文里对账，对不上就重答一次，
    再对不上就降级成"转人工确认"。误伤的代价是多重一次人工，
    漏判的代价是商家赔钱，所以宁可误伤。

两层校验：
    L1 数值维度校验（确定性）：答案里的"数字+维度"必须能在资料同一维度里找到。
    L2 二选一结论对齐（启发式）：用户问"A 还是 B"，答案选了 B 而资料里只有 A → 冲突。
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field

# ---------------------------------------------------------------- 归一化

_FULLWIDTH = str.maketrans("０１２３４５６７８９％：－～", "0123456789%:-~")
_DASHES = str.maketrans("–—−~", "----")

# 维度词 → 归一化后的维度名。顺序有意义：长词优先，避免"工作日"被"天"截断。
_UNITS = [
    ("个工作日", "工作日"),
    ("工作日", "工作日"),
    ("小时", "小时"),
    ("分钟", "分钟"),
    ("个月", "个月"),
    ("厘米", "cm"),
    ("cm", "cm"),
    ("公斤", "kg"),
    ("kg", "kg"),
    ("元", "元"),
    ("块", "元"),
    ("天", "天"),
    ("日", "天"),
    ("%", "%"),
    ("折", "折"),
    ("倍", "倍"),
    ("次", "次"),
    ("件", "件"),
    ("码", "码"),
]

_UNIT_PATTERN = "|".join(re.escape(u) for u, _ in _UNITS)
_NUM = r"\d+(?:\.\d+)?"
_RANGE_RE = re.compile(rf"({_NUM})\s*(?:[-~]|至|到)\s*({_NUM})\s*({_UNIT_PATTERN})")
_SINGLE_RE = re.compile(rf"({_NUM})\s*({_UNIT_PATTERN})")
# 尺码符号：S/M/L/XL/XXL 等，允许紧跟"码"或不跟（但必须独立成词）
_SIZE_RE = re.compile(r"(?<![A-Za-z])(XXS|XXL|XS|XL|S|M|L)(?![A-Za-z])")
# 二选一句式
_CHOICE_SPLIT = re.compile(r"还是|或者|或是|、|，|,")


def normalize(text: str) -> str:
  """全角转半角、统一破折号、压缩空白。"""
  if not text:
    return ""
  return re.sub(r"\s+", " ", text.translate(_FULLWIDTH).translate(_DASHES)).strip()


def _unit_of(raw_unit: str) -> str:
  for unit, canonical in _UNITS:
    if raw_unit == unit:
      return canonical
  return raw_unit


@dataclass
class Violation:
  layer: str          # "L1" / "L2"
  detail: str         # 人类可读
  value: str = ""     # 冲突的具体锚点

  def __str__(self) -> str:
    return f"[{self.layer}] {self.detail}"


@dataclass
class GuardResult:
  passed: bool
  violations: list[Violation] = field(default_factory=list)
  # 答案里被校验过的锚点数量（用于演示"守卫生效覆盖了多少处"）
  checked: int = 0

  def as_dict(self) -> dict:
    return {
      "passed": self.passed,
      "checked": self.checked,
      "violations": [{"layer": v.layer, "detail": v.detail, "value": v.value} for v in self.violations],
    }


# ---------------------------------------------------------------- 抽取

def extract_number_anchors(text: str) -> list[tuple[str, list[str]]]:
  """抽 (维度, [数字...]) 。区间会拆开各数字，但维度一致。"""
  t = normalize(text)
  out: list[tuple[str, list[str]]] = []
  consumed: list[tuple[int, int]] = []

  for m in _RANGE_RE.finditer(t):
    dim = _unit_of(m.group(3))
    out.append((dim, [m.group(1), m.group(2)]))
    consumed.append((m.start(), m.end()))

  for m in _SINGLE_RE.finditer(t):
    # 已被区间覆盖的跳过
    if any(s <= m.start() < e for s, e in consumed):
      continue
    dim = _unit_of(m.group(2))
    out.append((dim, [m.group(1)]))

  return out


def extract_sizes(text: str) -> set[str]:
  """抽尺码符号，并统一大写。"""
  return {m.group(1).upper() for m in _SIZE_RE.finditer(normalize(text))}


def _dimension_pool(context: str) -> dict[str, set[str]]:
  """资料里每个维度出现过哪些数字。"""
  pool: dict[str, set[str]] = {}
  for dim, nums in extract_number_anchors(context):
    pool.setdefault(dim, set()).update(nums)
  return pool


def _num_in(n: str, text: str) -> bool:
  """n 以独立数字形式出现（不与相邻数字粘连，避免 3 命中 30）。

  还必须排除「列表编号」：知识库原文里大量出现「1. 单笔订单满99元包邮」这种
  序号，如果不排除，"1" 就会被当成数值命中，导致守卫误判通过。
  这正是 #72 运费险漏判的真实原因（答案编造"1-3 个工作日"，而证据里只有
  「1.」「3.」两个序号，守卫以为数值对得上）。
  """
  for m in re.finditer(rf"(?<!\d){re.escape(n)}(?!\d)", text):
    if text[m.end():m.end() + 1] in ".、)）．":   # 列表编号，不是数值
      continue
    return True
  return False


def _all_numbers(text: str) -> set[str]:
  return set(re.findall(_NUM, normalize(text)))


# ---------------------------------------------------------------- L1

def check_numbers(answer: str, evidence: str) -> list[Violation]:
  """答案里的每个"数字+维度"，必须在该维度的资料池里。

  资料没标单位时（常见于 Markdown 表格，单位写在表头），退化为
  「答案里的数字必须独立出现在资料中」——表格场景下这是必要的兜底。
  """
  pool = _dimension_pool(evidence)
  ev_text = normalize(evidence)
  ev_nums = _all_numbers(ev_text)
  violations: list[Violation] = []

  for dim, nums in extract_number_anchors(answer):
    allowed = pool.get(dim)
    if not allowed:
      # 资料里没有该维度的带单位数值 → 退化为裸数字比对
      for n in nums:
        if not _num_in(n, ev_text):
          violations.append(Violation(
            "L1", f"答案「{n} {dim}」在资料中找不到对应数值", f"{n}{dim}",
          ))
      continue
    for n in nums:
      if n not in allowed and not _num_in(n, ev_text):
        violations.append(Violation(
          "L1",
          f"答案「{n} {dim}」与资料不符（资料中该维度为 {'/'.join(sorted(allowed))}）",
          f"{n}{dim}",
        ))

  # 尺码单独校验：答案里的尺码符号必须在资料里出现过
  ans_sizes = extract_sizes(answer)
  ctx_sizes = extract_sizes(evidence)
  if ans_sizes and ctx_sizes:
    for s in sorted(ans_sizes - ctx_sizes):
      violations.append(Violation(
        "L1", f"答案给出「{s} 码」，但资料中只有 {'/'.join(sorted(ctx_sizes))} 码", f"{s}码",
      ))

  return violations


# ---------------------------------------------------------------- L2

# 二选一句式里常见的虚词/动词，拆选项时剔除
_STOP = {
  "退款", "的是", "是什", "什么", "怎么", "多少", "可以", "能不", "不能", "如果",
  "请问", "一下", "我们", "你们", "这个", "那个", "时候", "的话", "还是", "或者",
}


def _ngrams(text: str, sizes=(2, 3)) -> set[str]:
  """生成业务词候选 n-gram，过滤含虚词的片段。"""
  t = normalize(text)
  out: set[str] = set()
  for size in sizes:
    for i in range(len(t) - size + 1):
      g = t[i:i + size]
      if not re.fullmatch(r"[\u4e00-\u9fa5]+", g):
        continue
      if g in _STOP or any(ch in g for ch in "的了是吗呢呀吧啊我你他她这那算按和与或还在有没么什怎如果但就都也很更最个件钱"):
        continue
      out.add(g)
  return out


def check_choice_conflict(answer: str, evidence: str, question: str) -> list[Violation]:
  """证据覆盖检测：答案用的词问句里有、资料里没有，而资料里有问句中的**另一个**选项。

  这就是 #85 的形态——用户问"按实付还是按原价"，答案说"按原价"，
  而资料原文是"实付金额"。凡是这种"资料里的词被换掉了"的情况，都该降级人工确认。
  """
  if not re.search(r"还是|或者|或是", normalize(question)):
    return []

  ans, ev = normalize(answer), normalize(evidence)
  q_terms = _ngrams(question)
  if not q_terms:
    return []

  used_not_grounded = {t for t in q_terms if t in ans and t not in ev}
  grounded_not_used = {t for t in q_terms if t in ev and t not in ans}

  if not used_not_grounded or not grounded_not_used:
    return []

  # 挑最长的那个作为代表（更可读，也更少误判）
  bad = max(used_not_grounded, key=len)
  good = max(grounded_not_used, key=len)
  return [Violation(
    "L2",
    f"答案选用了「{bad}」，但资料里只有「{good}」——用户问的是二选一，结论被换掉了",
    bad,
  )]


# ---------------------------------------------------------------- 对外

# ---------------------------------------------------------------- L3 尺码区间归属
#
# 为什么需要这一层（2026-11-03 修正）：
# 前两层只校验"答案里的数字在资料里出现过"。但尺码表的真实形态是
# `| S | 155-160 | 40-48 |`，只要整张表被检索到，"165 / 55 / 160 / 48" 全部
# 都算"出现过"，#7 答 S 就永远查不出来。上一版把这种情况解释成"规则判断不了
# 165/55 算不算偏瘦"——这个解释是错的，且是在替实现缺陷找台阶。
# 真实情况是：**根本不需要判断偏瘦**。S 码区间是 155-160cm / 40-48kg，
# 买家 165cm/55kg 在身高、体重两维上都超出上界，这是纯区间运算。
# 所以这一层做的是"数值落在哪个码的区间里"，而不是"这个人体型怎么描述"。

_TABLE_LINE = re.compile(r"^\s*\|(.+?)\|\s*$")
_CELL_RANGE = re.compile(r"^(\d+(?:\.\d+)?)\s*[-~至到]\s*(\d+(?:\.\d+)?)$")
_SIZE_LABEL = re.compile(r"^(XXS|XS|S|M|L|XL|XXL|\d{2,3})$")
# 表头列名 → 维度。只认这些，避免把"年龄"之类的列当成身体尺寸去卡。
_TABLE_DIMS = ("身高", "体重", "胸围", "腰围", "肩宽")
# 尺码由小到大，用于"偏瘦可选小一码"这种例外条款
_SIZE_ORDER = ["XXS", "XS", "S", "M", "L", "XL", "XXL"]
# 例外条款只在买家**自己说出来**时才生效。买家没说瘦，就不能拿"偏瘦可选小一码"
# 去解释一个明显超出区间的推荐——这是"例外不能凌驾主表"。
_SLIM_HINT = re.compile(r"偏瘦|很瘦|比较瘦|瘦|骨架小|单薄")


def _normalize_keep_lines(text: str) -> str:
  """同 normalize，但保留换行——表格解析必须按行读，压平就全毁了。"""
  if not text:
    return ""
  t = text.translate(_FULLWIDTH).translate(_DASHES)
  return "\n".join(re.sub(r"[ \t\u3000]+", " ", ln).strip() for ln in t.splitlines())


def parse_size_table(evidence: str) -> list[dict]:
  """解析资料里的 markdown 尺码表 → [{size, dims: {身高: (lo, hi), ...}}]。

  只解析"第一列是尺码符号、表头含身高/体重等维度"的表；解析不到就返回空，
  这一层自动不生效，不会误伤其它题型。
  """
  rows = []
  lines = _normalize_keep_lines(evidence).splitlines()
  header: list[str] | None = None

  for i, line in enumerate(lines):
    m = _TABLE_LINE.match(line)
    if not m:
      header = None
      continue
    cells = [c.strip() for c in m.group(1).split("|")]

    # 分隔行 |---|---| 供下一行开始读数据
    if all(re.fullmatch(r":?-{2,}:?", c or "-") for c in cells):
      continue

    if "尺码" in (cells[0] if cells else ""):
      header = cells
      continue

    if not header or len(cells) < 2:
      continue
    if not _SIZE_LABEL.match(cells[0].upper()):
      continue

    dims: dict[str, tuple[float, float]] = {}
    for col, cell in zip(header[1:], cells[1:]):
      dim = next((d for d in _TABLE_DIMS if d in (col or "")), None)
      if not dim:
        continue
      r = _CELL_RANGE.match(cell)
      if r:
        dims[dim] = (float(r.group(1)), float(r.group(2)))
    if dims:
      rows.append({"size": cells[0].upper(), "dims": dims})

  return rows


def parse_body_numbers(question: str) -> dict[str, float]:
  """从买家问题里抽身体数值。

  只认两种写法，宁可少抽也不乱猜：
  ① 显式带维度词：身高165 / 体重是55kg
  ② 成对简写：165cm/55kg、165/55（行业里默认"身高/体重"）
  """
  q = normalize(question or "")
  out: dict[str, float] = {}

  for dim in _TABLE_DIMS:
    m = re.search(rf"{dim}\s*(?:是|为|大概|约|:|：)?\s*(\d{{2,3}}(?:\.\d+)?)", q)
    if m:
      out[dim] = float(m.group(1))

  if "身高" not in out and "体重" not in out:
    # ① 带单位的空格写法（买家最常用的说法）：165cm 55kg / 165厘米 55公斤
    #    实测踩过：原先只认 165/55 这种带分隔符的写法，买家写「我165cm 55kg」时
    #    整段解析返回 {}，check_size_fit 直接 return —— L3 等于从未生效，
    #    而自测用的样例恰好是带 / 的写法，所以自测全绿却拦不住线上。
    unit_pair = re.search(
        r"(\d{2,3})\s*(?:cm|厘米|公分)\s*[,，、/]?\s*(\d{2,3})\s*(?:kg|公斤|千克)", q
    )
    if unit_pair:
      out.setdefault("身高", float(unit_pair.group(1)))
      out.setdefault("体重", float(unit_pair.group(2)))
    else:
      # ② 分隔符简写：165/55
      pair = re.search(
          r"(\d{2,3})\s*(?:cm|厘米)?\s*[/、,，]\s*(\d{2,3})\s*(?:kg|公斤)?", q
      )
      if pair:
        out.setdefault("身高", float(pair.group(1)))
        out.setdefault("体重", float(pair.group(2)))

  return out


def _covered_sizes(table: list[dict], body: dict[str, float], slim: bool) -> set[str]:
  """哪些尺码的区间覆盖了买家的数值（闭区间，边界重叠都算覆盖）。"""
  hit: set[str] = set()
  for row in table:
    dims = row["dims"]
    used = [d for d in body if d in dims]
    if not used:
      continue
    if all(dims[d][0] <= body[d] <= dims[d][1] for d in used):
      hit.add(row["size"])
      # 例外条款：买家自己说了偏瘦，才允许往小一码放宽
      if slim and row["size"] in _SIZE_ORDER:
        idx = _SIZE_ORDER.index(row["size"])
        if idx > 0:
          hit.add(_SIZE_ORDER[idx - 1])
  return hit


def check_size_fit(answer: str, evidence: str, question: str) -> list[Violation]:
  """答案推荐的尺码，必须落在买家数值所覆盖的尺码区间里。"""
  ans_sizes = extract_sizes(answer) | {
    m.group(1).upper()
    for m in re.finditer(r"(\d{2,3})\s*码", normalize(answer))
  }
  if not ans_sizes:
    return []

  body = parse_body_numbers(question)
  if not body:
    return []

  table = parse_size_table(evidence)
  if not table:
    return []

  allowed = _covered_sizes(table, body, bool(_SLIM_HINT.search(normalize(question))))
  if not allowed:
    return []   # 买家数值超出整张表，不下判断（交给别的层/人工）

  # 严格判定：答案里出现的每个尺码都必须落在覆盖区间内。
  # 原先写的是「ans_sizes & allowed 非空即放行」，实测踩过：
  # 165cm/55kg 应属 M 或 L，模型答「S码或M码」，因为 M 合法就整条通过，
  # 错误的 S 被顺带放过。尺码答错会直接导致买家买错→退货，
  # 所以这里必须逐个码判定，宁可严、不可漏。
  illegal = ans_sizes - allowed
  if not illegal:
    return []

  got = "/".join(sorted(ans_sizes))
  want = "/".join(sorted(allowed))
  detail = [f"资料尺码表里 {'、'.join(sorted(allowed))} 的区间覆盖买家 {body}"]
  for row in table:
    if row["size"] in ans_sizes:
      span = "，".join(f"{k} {v[0]:g}-{v[1]:g}" for k, v in row["dims"].items() if k in body)
      if span:
        detail.append(f"而答案推荐的 {row['size']} 码是 {span}")
  return [Violation("L3", "；".join(detail) + f"，应推荐 {want}", got)]


def scope_evidence(question: str, docs: list[dict]) -> tuple[list[dict], str]:
  """按问题里最长的、能在资料里找到的业务词，把资料缩到同主题的那几篇。

  不这么做会出现「同单位跨主题串台」：#72 问的是运费险到账时效，命中的资料里
  有一篇退换货政策写着「支付宝/微信 1-3 个工作日」，于是模型编造的
  「1-3 个工作日」在数值池里"合法"通过了校验——数字对得上，主题却是另一件事。
  缩到同主题文档后，运费险原文的「3-5 个工作日」才对得上账。

  返回 (缩后的资料, 用来圈定的词)。圈不到时原样返回。
  """
  if not docs or len(docs) < 2:
    return docs, ""
  # 同一篇文档被切成多个片段时，"缩到同主题"会缩成其中一片，反而丢掉正确数值
  if len({(d.get("title") or "") for d in docs}) == 1:
    return docs, ""
  q = normalize(question or "")
  for size in range(min(6, len(q)), 2, -1):
    for i in range(len(q) - size + 1):
      term = q[i:i + size]
      # 只用纯中文业务词圈定；带数字的片段（如"身高165"）会把范围缩得太死
      if not re.fullmatch(r"[\u4e00-\u9fa5]+", term):
        continue
      hit = [
        d for d in docs
        if term in normalize(d.get("text") or "") or term in normalize(d.get("title") or "")
      ]
      # 必须"命中但不全覆盖"，否则说明这个词区分不出主题
      if 0 < len(hit) < len(docs):
        return hit, term
  return docs, ""


def check(answer: str, evidence: str, question: str = "") -> GuardResult:
  """统一入口。evidence = 检索到的资料原文（可拼上用户问题本身）。

  注意：把用户问题也放进 evidence 是必要的——买家问"我 165cm/55kg 穿什么码"，
  答案复述 165/55 是合理的，不该被判成编造。
  """
  evidence = evidence or ""
  question = question or ""
  haystack = f"{evidence}\n{question}"

  violations = check_numbers(answer, haystack)
  violations += check_choice_conflict(answer, evidence, question)
  # L3 用"原始资料"而不是 haystack：区间必须来自尺码表本身，不能来自买家复述
  violations += check_size_fit(answer, evidence, question)

  checked = len(extract_number_anchors(answer)) + len(extract_sizes(answer))
  return GuardResult(passed=not violations, violations=violations, checked=checked)


RETRY_SUFFIX = (
  "\n\n【硬性约束】上一版回答使用了资料中没有的数值或结论（{detail}）。"
  "请只使用上方「政策资料」中**逐字出现**的数字、单位、尺码与结论重新回答；"
  "资料里没有的，直接说「这个需要人工确认」并停止作答。"
)

# 兜底话术：不猜、不给数字、交给人。
ANCHOR_DOWNGRADE_NOTE = "这个问题涉及政策里的具体数字，我需要跟人工核对一下再回复您，已为您转接。"

# 判断一段回答是否在"陈述可核验的政策事实"，还是只是寒暄/要订单号/转人工。
# 只有前一种才值得校验，否则会把"请稍等"也拦下来，造成无意义转人工。
_FACTUAL_KEYWORDS = re.compile(
  r"包邮|运费|上门取件|优惠券|实付|原价|不支持|不能退|可以退|七天|7天|无理由|"
  r"换货|到账|时效|包退|包换|拒收|洗涤|吊牌|拆封"
)


def looks_factual(answer: str) -> bool:
  """答案是否包含可核验的政策事实（数值/尺码/政策结论）。"""
  t = normalize(answer or "")
  if not t:
    return False
  if extract_number_anchors(t) or extract_sizes(t):
    return True
  return bool(_FACTUAL_KEYWORDS.search(t))


# ---------------------------------------------------------------- 自测

def _selftest() -> None:
  """回归 4 条真实编造。

  注意（2026-11-03 修正）：早先这里是手写的"简化资料"，比如只给一行
  「M 码 160-165」，于是 #7 答 S 能被"尺码不在资料里"轻易抓到——
  但生产里检索到的是整张表，S 本来就在表里，这条用例是假通过。
  现在改用知识库真实全文，自测环境必须和生产同构，否则自测就是在骗自己。
  """
  SIZE_TABLE = """云裳服饰尺码对照表

一、女装尺码（标准码）
| 尺码 | 身高(cm) | 体重(kg) | 胸围(cm) | 腰围(cm) |
|------|---------|---------|---------|---------|
| S | 155-160 | 40-48 | 82-86 | 62-66 |
| M | 160-165 | 48-55 | 86-90 | 66-70 |
| L | 165-170 | 55-62 | 90-94 | 70-74 |
| XL | 170-175 | 62-70 | 94-98 | 74-78 |
| XXL | 175-180 | 70-80 | 98-104 | 78-84 |

三、选码建议
2. 偏瘦体型可选小一码，偏胖体型建议选大一码。"""

  cases = [
    # (说明, 答案, 资料, 问题, 期望是否拦截)
    # ⚠️ 2026-11-03 补：以上用例都带「身高/体重」字样，走的是维度词分支，
    # 而买家最常用的是「我165cm 55kg」这种只写数值的说法，走成对分支。
    # 只用工整样例测，就会得到"自测全绿、线上从不生效"的假安全。
    ("真实问法「165cm 55kg」答 M（解析器必须能认出数值，不该被拦）",
     "建议选M码。",
     SIZE_TABLE, "我165cm 55kg 穿什么码", False),
    ("真实问法「165cm 55kg」答 S（应被拦）",
     "建议选S码。",
     SIZE_TABLE, "我165cm 55kg 穿什么码", True),
    ("#7 尺码答 S 应为 M（真实全文，S 也在表里）",
     "您身高165cm、体重55kg，建议选择S码。",
     SIZE_TABLE, "我身高165体重55kg穿什么码？", True),
    ("#7 正确回答 M（不该被拦）",
     "您身高165cm、体重55kg，建议选M码。",
     SIZE_TABLE, "我身高165体重55kg穿什么码？", False),
    ("#7 给 M/L 两个边界码（不该被拦）",
     "按表格 165cm、55kg 正好在 M 和 L 的交界，M 或 L 都可以。",
     SIZE_TABLE, "我身高165体重55kg穿什么码？", False),
    ("#7 买家自己说偏瘦，选小一码成立（不该被拦）",
     "您偏瘦，可以选M码。",
     SIZE_TABLE, "我身高165体重55kg，我比较瘦，穿什么码？", False),
    ("#66 腰围 68-72 vs 资料 70-74",
     "女装L码的腰围通常在68-72厘米之间。",
     "| 尺码 | 身高 | 体重 | 胸围 | 腰围 |\n| L | 165-170 | 55-62 | 90-94 | 70-74 |",
     "女装L码的腰围是多少？", True),
    ("#72 运费险 1-3 天 vs 资料 3-5 个工作日",
     "理赔申请提交后，保险公司会在1-3个工作日内完成审核。",
     "运费险理赔：退货退款完成后3-5个工作日到账，理赔上限12元。",
     "运费险理赔的钱什么时候到？", True),
    ("#85 答'按原价'但资料写'按实付'",
     "退款金额通常是按照原价来计算的。",
     "四、部分退款：使用优惠券的订单，退款金额为实付金额（不含优惠券）。",
     "退款金额是按实付金额算还是按原价算？", True),
    ("正确回答（不该被拦）",
     "云裳服饰满99元包邮，未满收8元运费。",
     "包邮规则：单笔订单满99元包邮；未满99元收取8元运费。",
     "多少钱包邮？", False),
    ("正常转人工话术（不该被拦）",
     "这个我需要跟人工确认一下，稍等。",
     "运费险理赔上限12元。",
     "能赔多少？", False),
  ]

  ok = 0
  for name, ans, ctx, q, expect_blocked in cases:
    r = check(ans, ctx, q)
    blocked = not r.passed
    flag = "✅" if blocked == expect_blocked else "❌"
    if blocked == expect_blocked:
      ok += 1
    detail = "; ".join(str(v) for v in r.violations) or "无"
    print(f"{flag} {name}\n     拦截={blocked} 期望={expect_blocked} 检查锚点={r.checked} 命中={detail}")

  print(f"\n自测结果：{ok}/{len(cases)} 通过")


if __name__ == "__main__":
  _selftest()
