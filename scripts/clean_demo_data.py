"""录制前清理线上测试数据。

背景：2026-11-10 换模型 / 统一知识库口径时，在线上跑了大量冒烟测试与延迟测试，
每次提问都会新建一条「访客」会话，导致 company 1 有 41 条会话、其中 35 条是测试残留，
知识缺口里也留了 3 条「狗粮」测试条目。录屏镜头一扫就会露出来。

保留原则：
  - 会话：只保留 5 条【演示】会话（id 61-65），其余全删
  - 知识缺口：只保留「生气」（脚本段 6 要讲的那条），其余全删

用法：
  python scripts/clean_demo_data.py --dry-run     # 只看，不动
  python scripts/clean_demo_data.py --apply       # 先备份再删
"""
import os
import sys
import base64

import paramiko

HOST = os.environ.get("XIAOYUN_DEPLOY_HOST", "47.116.143.103")
USER = os.environ.get("XIAOYUN_DEPLOY_USER", "root")
PWD = os.environ.get("XIAOYUN_DEPLOY_PASSWORD", "")
CONTAINER = "xiaoyun_backend"

# 保留白名单
KEEP_CONV_MAX_ID = 65        # 会话 id <= 65 全部保留（61-65 是【演示】数据）
KEEP_GAP_KEYWORD = "生气"     # 知识缺口只留这条

INSPECT = r'''
import sqlite3, os, json
p = [d for d in ["/app/data/xiaoyun.db", "/app/xiaoyun.db"] if os.path.exists(d)][0]
cn = sqlite3.connect(p)
out = {"db": p, "tables": {}, "conv": [], "gaps": []}

# 哪些表带 conversation_id
for (t,) in cn.execute("select name from sqlite_master where type='table'"):
    cols = [r[1] for r in cn.execute("PRAGMA table_info(%s)" % t)]
    if "conversation_id" in cols:
        out["tables"][t] = cols

for r in cn.execute("select id, customer_name, status, created_at from conversations where company_id=1 order by id"):
    cid = r[0]
    n = cn.execute("select count(*) from messages where conversation_id=?", (cid,)).fetchone()[0]
    out["conv"].append({"id": cid, "name": r[1], "status": r[2], "at": r[3], "msgs": n})

for r in cn.execute("select id, question, status from knowledge_gaps where company_id=1 order by id"):
    out["gaps"].append({"id": r[0], "q": r[1], "status": r[2]})

print("@@JSON@@" + json.dumps(out, ensure_ascii=False))
'''

CLEAN = r'''
import sqlite3, os, json, shutil, datetime
p = [d for d in ["/app/data/xiaoyun.db", "/app/xiaoyun.db"] if os.path.exists(d)][0]
stamp = datetime.datetime.now().strftime("%Y%m%d_%H%M%S")
bak = p + ".bak_" + stamp
shutil.copy2(p, bak)

KEEP_MAX = __KEEP_MAX__
KEEP_KW = __KEEP_KW__
cn = sqlite3.connect(p)
res = {"backup": bak}

kill = [r[0] for r in cn.execute("select id from conversations where company_id=1 and id > ?", (KEEP_MAX,))]
res["kill_convs"] = len(kill)

if kill:
    q = ",".join("?" * len(kill))
    for (t,) in cn.execute("select name from sqlite_master where type='table'"):
        cols = [r[1] for r in cn.execute("PRAGMA table_info(" + t + ")")]
        if "conversation_id" in cols and t != "conversations":
            n = cn.execute("delete from " + t + " where conversation_id in (" + q + ")", kill).rowcount
            res["del_" + t] = n
    res["del_conversations"] = cn.execute("delete from conversations where id in (" + q + ")", kill).rowcount

cn.execute("delete from knowledge_gaps where company_id=1 and question not like ?", ("%" + KEEP_KW + "%",))
cn.commit()

res["final_convs"] = cn.execute("select count(*) from conversations where company_id=1").fetchone()[0]
res["final_waiting"] = cn.execute("select count(*) from conversations where company_id=1 and status='waiting_human'").fetchone()[0]
res["final_gaps"] = cn.execute("select count(*) from knowledge_gaps where company_id=1").fetchone()[0]
res["final_docs"] = cn.execute("select count(*) from knowledge_docs where company_id=1").fetchone()[0]
print("@@JSON@@" + json.dumps(res, ensure_ascii=False))
'''


def _run(ssh, code):
    b = base64.b64encode(code.encode()).decode()
    cmd = (
        'docker exec %s python -c "import base64;exec(base64.b64decode(\'%s\').decode())"'
        % (CONTAINER, b)
    )
    _, out, err = ssh.exec_command(cmd, timeout=180)
    o = out.read().decode("utf-8", "ignore")
    e = err.read().decode("utf-8", "ignore")
    for line in o.splitlines():
        if line.startswith("@@JSON@@"):
            import json
            return json.loads(line[len("@@JSON@@"):])
    raise RuntimeError("no json. stdout=%s stderr=%s" % (o[:500], e[:500]))


def main():
    apply = "--apply" in sys.argv
    if not PWD:
        print("缺 XIAOYUN_DEPLOY_PASSWORD")
        return 1

    ssh = paramiko.SSHClient()
    ssh.set_missing_host_key_policy(paramiko.AutoAddPolicy())
    ssh.connect(HOST, 22, USER, PWD, timeout=20, look_for_keys=False, allow_agent=False)
    try:
        info = _run(ssh, INSPECT)
        print("数据库:", info["db"])
        print()
        print("=== 当前 %d 条会话 ===" % len(info["conv"]))
        for c in info["conv"]:
            keep = "保留" if c["id"] <= KEEP_CONV_MAX_ID else "删除"
            print("  [%s] #%-4s %-14s %-14s 消息%s条  %s"
                  % (keep, c["id"], c["name"], c["status"], c["msgs"], c["at"]))
        print()
        print("=== 知识缺口 %d 条 ===" % len(info["gaps"]))
        for g in info["gaps"]:
            keep = "保留" if KEEP_GAP_KEYWORD in (g["q"] or "") else "删除"
            print("  [%s] #%-3s %s (%s)" % (keep, g["id"], g["q"], g["status"]))
        print()

        if not apply:
            print("--- dry-run，未改动。确认无误后加 --apply 执行 ---")
            return 0

        code = CLEAN.replace("__KEEP_MAX__", str(KEEP_CONV_MAX_ID)).replace(
            "__KEEP_KW__", repr(KEEP_GAP_KEYWORD)
        )
        res = _run(ssh, code)
        print("备份:", res.get("backup"))
        print("删除会话:", res.get("kill_convs"), "条；明细:", {k: v for k, v in res.items() if k.startswith("del_")})
        print()
        print("=== 清理后 ===")
        print("  会话 %s 条（待人工 %s 条）" % (res.get("final_convs"), res.get("final_waiting")))
        print("  知识缺口 %s 条" % res.get("final_gaps"))
        print("  知识库 %s 篇" % res.get("final_docs"))
    finally:
        ssh.close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
