"""RAG 编排服务 - 文档分块、索引、检索"""
import logging
import re

from sqlalchemy.orm import Session

from app.database import SessionLocal
from app.models import KnowledgeDoc
from app.services.embedding import embedding_service
from app.services.vector_store import get_vector_store

logger = logging.getLogger(__name__)

# 分块参数
CHUNK_SIZE = 400
CHUNK_OVERLAP = 50

# 熔断状态统一由 embedding_service 管理（2026-11-06）。
# 旧实现在这里另存一份 _EMBED_DOWN_UNTIL，和 embedding 服务各记各的，
# 结果一处熔断另一处照旧重试，等于没熔断。
# 现在 embedding_service 内部按错误类型分档熔断（致命 10min / 网络 60s）并落盘，
# 进程重启后仍然生效——否则每次重启都要重新白等一轮。
EMBED_COOLDOWN_SEC = 60  # 保留常量，兼容旧引用

# 虚词 2-gram：这类词在任何问句里都有，命中它们不代表主题相关
_STOP_GRAMS = {
    "什么", "么时", "时候", "候到", "的钱", "可以", "我的", "请问", "多少",
    "怎么", "怎样", "如何", "是不", "不是", "这个", "那个", "你们", "我们",
    "一下", "能不", "不能", "要不", "要不", "还是", "或者",
}

# 口语说法 → 语料里的书面词（仅在词面检索零命中时启用，见 keyword_search）。
# 只收「同义改写」这一类，不做语义联想：加错一个词，就会把无关文档塞进证据。
_SYNONYM = {
    "偏大": "尺码", "偏小": "尺码", "版型": "尺码", "修身": "尺码", "宽松": "尺码",
    "几码": "尺码", "码数": "尺码", "穿多大": "尺码",
    "邮费": "运费", "快递费": "运费", "包邮": "运费",
    "几天到": "时效", "多久到": "时效", "多长时间": "时效",
    "退货": "退换货", "换货": "退换货", "退款": "退换货",
}


# 结构边界：小节标题必须独立成块。
# 「一、赔偿标准」和「一、质量问题定义」语义完全不同，被塞进同一块后 embedding
# 是两者的平均值，问"过敏怎么赔"就召不回来（2026-11-05 实测 #46 的根因）。
_SECTION_BOUNDARY = re.compile(
  r"^(?:[一二三四五六七八九十]+、|Q\d+\s*[：:]|第[一二三四五六七八九十]+[章节部分])"
)


def split_text(text: str) -> list[str]:
  """按文档结构切块：先在小节边界硬切，再聚合成不超过 CHUNK_SIZE 的块。

  两处与旧实现的差别（2026-11-05）：
  1. 旧实现只按空行分段，一篇 431 字的文档只切出 2 块（345 + 81），
     「三、赔偿标准」被埋在第一块尾部，语义被稀释到召不回来。
  2. 每块前置文档标题（contextual chunk），让脱离原文的碎块仍带主题语境。
  """
  raw_lines = text.strip().split("\n")
  doc_title = raw_lines[0].strip() if raw_lines else ""

  blocks: list[str] = []
  buf: list[str] = []
  for line in raw_lines[1:]:
    s = line.strip()
    if not s:
      continue
    if _SECTION_BOUNDARY.match(s) and buf:
      blocks.append("\n".join(buf).strip())
      buf = [s]
    else:
      buf.append(s)
  if buf:
    blocks.append("\n".join(buf).strip())

  # 每个结构小节独立成块，不跨小节合并。
  # 旧实现为了"填满 400 字"把「一、定义 / 二、流程 / 三、赔偿标准」合到一块，
  # 语义被平均化，问"过敏怎么赔"召回的永远是"一、定义"。宁可块多块小，也要一块一义。
  chunks: list[str] = []
  for block in blocks:
    if len(block) <= CHUNK_SIZE:
      chunks.append(block)
      continue
    for i in range(0, len(block), CHUNK_SIZE - CHUNK_OVERLAP):
      chunks.append(block[i : i + CHUNK_SIZE])

  if not chunks:
    return [text[:CHUNK_SIZE]]
  # 前置标题，避免碎块丢失主题语境
  return [
    c if (not doc_title or c.startswith(doc_title)) else f"{doc_title}\n{c}"
    for c in chunks
  ]


def index_document(db: Session, doc: KnowledgeDoc) -> bool:
  """对单篇文档向量化并写入 FAISS（先移除旧块再添加新块）"""
  store = get_vector_store(doc.company_id)
  store.remove_doc_vectors(doc.id)

  chunks = split_text(doc.content)
  if not chunks:
    doc.is_indexed = False
    db.commit()
    return False

  try:
    embeddings = embedding_service.embed_batch(chunks)
    store.add_chunks(doc.id, doc.title, doc.category, chunks, embeddings)
    doc.is_indexed = True
    db.commit()
    return True
  except ValueError:
    doc.is_indexed = False
    db.commit()
    return False


def rebuild_company_index(db: Session, company_id: int) -> int:
  """重建公司全部知识库索引，返回成功索引的文档数"""
  store = get_vector_store(company_id)
  store.clear()

  docs = db.query(KnowledgeDoc).filter(KnowledgeDoc.company_id == company_id).all()
  indexed_count = 0

  for doc in docs:
    chunks = split_text(doc.content)
    if not chunks:
      doc.is_indexed = False
      continue
    try:
      embeddings = embedding_service.embed_batch(chunks)
      store.add_chunks(doc.id, doc.title, doc.category, chunks, embeddings)
      doc.is_indexed = True
      indexed_count += 1
    except ValueError:
      doc.is_indexed = False

  db.commit()
  return indexed_count


def remove_document_index(company_id: int, doc_id: int):
  """从索引中移除文档向量块"""
  store = get_vector_store(company_id)
  store.remove_doc_vectors(doc_id)


def search_knowledge(company_id: int, query: str, top_k: int = 5) -> list[dict]:
    """RAG 检索：查询向量化后在 FAISS 中搜索 top_k 相关块。

    检索降级链（2026-11-03 新增，2026-11-06 重写熔断）：
      embedding 可用 → 向量检索
      embedding 熔断中 → 词面检索（0 次外部调用，0 等待）
      embedding 刚失败 → 词面检索 + 标记熔断
      两者都空     → 交给上层决定是否转人工

    为什么必须加这一层：智谱免费额度耗尽时接口返回
    「1113 余额不足或无可用资源包」，向量检索 100% 失败。没有兜底时，
    系统会静默退化成"模型凭常识回答"——尺码题就是这么答错的（答 S 应为 M），
    而日志里一切正常。有兜底之后，最差也只是检索质量下降，不会变成无据作答。

    2026-11-06 实测：额度耗尽 + 旧重试策略时，第一次检索要白等 6.53s
    （3 次重试 × 请求超时 0.3~0.5s + 1s + 2s 等待）。改后同一场景 0.02s。
    """
    # 熔断：刚失败过就别再调了，直接走词面（这一步是 0 等待的关键）
    if not embedding_service.is_available():
      return keyword_search(company_id, query, top_k=top_k)

    try:
        query_embedding = embedding_service.embed_text(query)
    except Exception as exc:  # noqa: BLE001  外部服务任何失败都应降级，不该让对话崩
        # 熔断标记由 embedding_service 内部完成（含错误分档与落盘）
        logger.warning("向量检索不可用，降级为词面检索：%s", exc)
        return keyword_search(company_id, query, top_k=top_k)

    return search_with_embedding(company_id, query_embedding, top_k=top_k)


def keyword_search(company_id: int, query: str, top_k: int = 5) -> list[dict]:
    """不依赖 embedding 的词面检索。

    知识库规模小（演示租户 8 篇 / 3893 字），用 2-gram 命中率打分就够用，
    不引入 jieba、BM25 这类新依赖。

    刻意返回**整篇文档**而不是切块：尺码表、运费表这类表格一旦被切成 400 字
    的块，表头会和数据行分家，下游校验（如尺码区间归属）就读不出表结构。
    小库场景下"整篇返回"比"精确切块"更有用。
    """
    text = re.sub(r"\s+", "", query or "")
    grams = {text[i : i + 2] for i in range(len(text) - 1)}
    grams = {g for g in grams if re.fullmatch(r"[\u4e00-\u9fa5A-Za-z0-9]{2}", g)}
    if not grams:
        return []

    db = SessionLocal()
    try:
        docs = (
            db.query(KnowledgeDoc)
            .filter(KnowledgeDoc.company_id == company_id)
            .all()
        )
        if not docs:
            return []

        doc_grams = {
            d.id: {re.sub(r"\s+", "", d.content or "")[i : i + 2]
                   for i in range(len(re.sub(r"\s+", "", d.content or "")) - 1)}
            for d in docs
        }
        # 去掉"什么""可以""我的"这类在所有文档里都出现的 2-gram，它们区分不出主题
        universal = {
            g for g in grams
            if sum(1 for gs in doc_grams.values() if g in gs) >= max(2, len(docs) - 1)
        }
        useful = (grams - universal) - _STOP_GRAMS
        if not useful:
            return []

        # 标题优先：标题是人工写的主题标签，比正文词频可靠。
        # 实测案例：问"运费险理赔什么时候到账"，《运费规则》和《退款时效》
        # 正文命中率完全并列（都 0.3636），词面分不出来；但只有《运费规则》
        # 标题里带"运费"。不按标题收敛的话，就会把《退款时效》里的
        # "1-3 个工作日"一起喂给模型，编造的时效反而变成"有据可依"。
        title_hit = [d for d in docs if any(g in (d.title or "") for g in useful)]
        pool = title_hit or docs

        scored = []
        for d in pool:
            hit = len(useful & doc_grams[d.id])
            if hit:
                scored.append((hit / len(useful), d))
        scored.sort(key=lambda x: x[0], reverse=True)

        # 只取 top-1，以及分数非常接近的（差 0.1 以内）——它们才是真并列。
        # 为什么不能直接给 top_k=3：词面兜底返回的是**整篇文档**，
        # 三篇一起给会把无关主题的条款一起塞进证据。实测后果是
        # 问"运费险什么时候到账"时，把《退款时效》里的
        # "支付宝/微信 1-3 个工作日"一起给了模型，编造的 "1-3 个工作日"
        # 于是在证据里"合法"了。少给几篇、给准一点，比多给安全。
        # 零命中兜底：口语说法可能在语料里一个字都不重合。
        # 实测：#6「这件衣服偏大还是偏小？」在《尺码对照表》里零 2-gram 命中
        # （表里只有"身高/体重/建议尺码"，没有"偏大/偏小"），
        # 词面检索返回空 → 置信度 0.05 → 被误转人工。
        # 这里只在**零命中**时做一次窄口径同义扩展重算，不影响任何原本有命中的查询。
        if not scored:
            extra = {v for k, v in _SYNONYM.items() if k in text}
            if extra:
                # 先按标题收敛（标题=人工主题标签，最可靠），再退到正文。
                # 分数刻意压低到 0.25：这是"猜"出来的相关性，
                # 不能和真实词面命中（可达 1.0）放在同一量级，
                # 否则一句话能同时命中 3 篇、每篇 0.95，置信度虚高。
                pool2 = [d for d in docs if any(t in (d.title or "") for t in extra)]
                if not pool2:
                    pool2 = [d for d in docs if any(t in (d.content or "") for t in extra)]
                scored = [(0.25, d) for d in pool2[:top_k]]
        if not scored:
            return []
        top_score = scored[0][0]
        picked = [(s, d) for s, d in scored if s >= top_score - 0.1][:top_k]

        return [
            {
                "doc_id": d.id,
                "title": d.title,
                "category": d.category,
                # 词面命中率与向量相似度不同源，这里映射到同一量级避免误判置信度
                "score": round(min(0.95, 0.55 + s * 0.4), 4),
                "text": d.content,
                "retrieval": "keyword_fallback",
                "keyword_hit_rate": round(s, 4),
            }
            for s, d in picked
        ]
    finally:
        db.close()


def search_with_embedding(company_id: int, query_embedding: list[float], top_k: int = 5) -> list[dict]:
    """用已向量化的查询做检索。评测等批量场景先统一 embed，避免逐题重复调外部 API。"""
    store = get_vector_store(company_id)
    return store.search(query_embedding, top_k=top_k)
