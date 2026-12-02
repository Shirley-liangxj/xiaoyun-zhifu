"""从尺码文档里移除男装段（对所有租户生效）。

⚠️ 教训：上一版用 `.first()` 只改了 company 3 那条，而检索走 DEFAULT_COMPANY_ID=1，
于是"改了但没生效"。库里存在两套重复知识库（company 1 / company 3），
任何知识库变更都必须按 company_id 全量处理，不能取第一条了事。
"""
import re

from app.agent.agent_loop import run_agent_turn
from app.database import SessionLocal
from app.models import Conversation, KnowledgeDoc, Message
from app.services.rag import rebuild_company_index

db = SessionLocal()
docs = db.query(KnowledgeDoc).filter(KnowledgeDoc.title.like("%尺码%")).all()
print(f"找到 {len(docs)} 条尺码文档：", [(d.id, d.company_id, len(d.content)) for d in docs])
if not docs:
    raise SystemExit("未找到尺码文档")

changed_companies = set()
for doc in docs:
    if "男装" not in doc.content:
        print(f"  id={doc.id} company={doc.company_id} 已无男装段，跳过")
        continue
    old = doc.content
    new = re.sub(r"二、男装尺码.*?(?=三、选码建议)", "", old, flags=re.S)
    new = new.replace("三、选码建议", "二、选码建议").replace("四、童装尺码", "三、童装尺码")
    new = new.replace(
        "云裳服饰尺码对照表",
        "云裳服饰尺码对照表（本店主营女装，以下为女装与童装尺码；若买家未说明性别，一律按女装推荐）",
        1,
    )
    new = re.sub(r"\n{3,}", "\n\n", new).strip()
    if "男装" in new or len(new) < 0.5 * len(old):
        print(f"  id={doc.id} 校验不通过，跳过（未写入）")
        continue
    doc.content = new
    changed_companies.add(doc.company_id)
    print(f"  id={doc.id} company={doc.company_id} {len(old)} -> {len(new)} 字")

db.commit()

for cid in sorted(changed_companies):
    n = rebuild_company_index(db, cid)
    print(f"[rebuild] company {cid} 重建 {n} 篇文档")

last = db.query(Conversation).order_by(Conversation.id.desc()).first()
max_id = last.id if last else 0

for q in ["我175cm 68kg 穿什么码", "我165cm 55kg 穿什么码", "我160cm 50kg 穿什么码"]:
    r = run_agent_turn(db, 1, q, conversation_id=None, customer_name="__size_fix__")
    ans = str(r.get("reply") or r.get("answer") or r.get("content") or "")
    print(f"\nQ: {q}\nA: {ans[:200]}")

for cv in db.query(Conversation).filter(Conversation.id > max_id).all():
    db.query(Message).filter(Message.conversation_id == cv.id).delete()
    db.delete(cv)
db.commit()
print("\n[cleanup] 测试会话已清理")
db.close()
