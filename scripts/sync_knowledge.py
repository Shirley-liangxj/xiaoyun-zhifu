"""把 knowledge_seed.py 的改动同步进已建好的库，并只重算改动过的文档向量。

为什么需要这个脚本：
  bootstrap.seed_knowledge(replace=False) 只要库里有文档就直接 return 0，
  所以改 knowledge_seed.py 后重启服务不会更新任何内容——看起来改了，线上一个字没变。

策略：按 title 做 upsert（存在则更新 content/category，不存在则插入），
      然后只对真正改动过的文档调 index_document()，避免整库重算。
      多模态 embedding 是 1 chunk 1 次请求（1~1.7s），全量重建要等一两分钟，
      只重算改动文档通常几秒。

用法：
  python scripts/sync_knowledge.py --dry-run     # 只看会改什么
  python scripts/sync_knowledge.py               # 本地执行
  python scripts/sync_knowledge.py --company 1
"""
import argparse
import os
import sys

BACKEND = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "backend")
sys.path.insert(0, BACKEND)
os.chdir(BACKEND)

from app.data.knowledge_seed import KNOWLEDGE_DOCS, QUICK_REPLIES  # noqa: E402
from app.database import SessionLocal  # noqa: E402
from app.models import KnowledgeDoc, QuickReply  # noqa: E402


def sync_docs(db, company_id: int, dry_run: bool) -> list:
    existing = {
        d.title: d
        for d in db.query(KnowledgeDoc).filter(KnowledgeDoc.company_id == company_id).all()
    }
    changed = []
    for spec in KNOWLEDGE_DOCS:
        title = spec["title"]
        doc = existing.get(title)
        if doc is None:
            print(f"  [新增] {title}")
            if not dry_run:
                doc = KnowledgeDoc(
                    company_id=company_id,
                    title=title,
                    content=spec["content"],
                    category=spec["category"],
                )
                db.add(doc)
                db.flush()
                changed.append(doc)
            continue
        if doc.content == spec["content"] and doc.category == spec["category"]:
            continue
        print(f"  [修改] {title}")
        if not dry_run:
            old_len, new_len = len(doc.content), len(spec["content"])
            doc.content = spec["content"]
            doc.category = spec["category"]
            changed.append(doc)
            print(f"        字数 {old_len} -> {new_len}")
    if not dry_run:
        db.commit()
    return changed


def sync_replies(db, company_id: int, dry_run: bool) -> int:
    """快捷话术按 (category,title) 对齐；返回改动条数。"""
    existing = {
        (r.category, r.title): r
        for r in db.query(QuickReply).filter(QuickReply.company_id == company_id).all()
    }
    n = 0
    for spec in QUICK_REPLIES:
        key = (spec["category"], spec["title"])
        row = existing.get(key)
        if row is None:
            print(f"  [话术新增] {spec['title']}")
            n += 1
            if not dry_run:
                db.add(QuickReply(company_id=company_id, **spec))
            continue
        if row.content != spec["content"]:
            print(f"  [话术修改] {spec['title']}")
            n += 1
            if not dry_run:
                row.content = spec["content"]
    if not dry_run:
        db.commit()
    return n


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--company", type=int, default=1)
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--skip-index", action="store_true")
    args = ap.parse_args()

    db = SessionLocal()
    try:
        print(f"=== 同步知识库 company_id={args.company} ===")
        changed = sync_docs(db, args.company, args.dry_run)
        n_reply = sync_replies(db, args.company, args.dry_run)

        if args.dry_run:
            print(f"\n[dry-run] 待更新文档 {len(changed) if changed else '?'} 篇，话术 {n_reply} 条，未写入")
            return

        print(f"\n文档改动 {len(changed)} 篇，话术改动 {n_reply} 条")

        if changed and not args.skip_index:
            from app.services.rag import index_document

            print("\n=== 重算改动文档向量 ===")
            for doc in changed:
                ok = index_document(db, doc)
                print(f"  {'OK  ' if ok else 'FAIL'} {doc.title}")
            print("索引已落盘：backend/data/faiss/")
        elif not changed:
            print("没有文档改动，跳过重建索引")
    finally:
        db.close()


if __name__ == "__main__":
    main()
