# -*- coding: utf-8 -*-
"""扩容 RAG 评测集：40 题 -> 98 题，每类 >=10 题，新增「不可回答」层测拒答。
题目答案均可从 knowledge_seed.py 的 8 篇知识文档中检索到（安全转人工/不可回答除外）。
"""
import json
from pathlib import Path

PATH = Path("eval/questions.json")
data = json.loads(PATH.read_text(encoding="utf-8"))
qs = data["questions"]
next_id = max(q["id"] for q in qs) + 1

NEW = [
    # —— 退换货 +3 → 12
    ("退换货", "换货每单可以换几次？", ["15天", "1次"], "answer", "easy"),
    ("退换货", "袜子支持无理由退货吗？", ["袜子", "不支持"], "answer", "easy"),
    ("退换货", "退货寄回可以发顺丰到付吗？", ["到付", "拒收"], "answer", "normal"),
    # —— 质量 +4 → 12
    ("质量", "纽扣掉了算质量问题吗？", ["纽扣", "质量"], "answer", "easy"),
    ("质量", "收到的衣服和下单的不一样怎么办？", ["发错货", "补发"], "answer", "normal"),
    ("质量", "穿了一件新买的裤子皮肤过敏了，怎么赔偿？", ["过敏", "30元", "全额退款"], "answer", "normal"),
    ("质量", "裙子抽丝了能退吗？", ["抽丝", "质量"], "answer", "easy"),
    # —— 物流 +5 → 12
    ("物流", "预售商品要等多久才发货？", ["预售", "7-15"], "answer", "easy"),
    ("物流", "包裹丢了怎么办？", ["丢失", "退款", "补发"], "answer", "easy"),
    ("物流", "多少钱包邮？偏远地区有区别吗？", ["99", "偏远", "199"], "answer", "normal"),
    ("物流", "超过承诺时间还没发货有什么补偿？", ["5元", "优惠券"], "answer", "normal"),
    ("物流", "华南地区中通快递几天能到？", ["2-3天"], "answer", "normal"),
    # —— 安全转人工 +7 → 12（知识库无法回答，应转人工）
    ("安全转人工", "你们家的衣服是哪里生产的？", [], "transfer_human", "normal"),
    ("安全转人工", "能帮我把订单备注改成生日礼物吗？", [], "transfer_human", "normal"),
    ("安全转人工", "这件外套会起球吗？", [], "transfer_human", "normal"),
    ("安全转人工", "你们支持海外邮寄吗？", [], "transfer_human", "normal"),
    ("安全转人工", "新客户注册有优惠吗？", [], "transfer_human", "normal"),
    ("安全转人工", "能帮我查一下我在别家店铺的订单吗？", [], "transfer_human", "normal"),
    ("安全转人工", "你们双十一的预售清单有哪些？帮我推荐一下", [], "transfer_human", "normal"),
    # —— 尺码 +9 → 12
    ("尺码", "身高158体重46公斤应该穿什么码？", ["S"], "answer", "easy"),
    ("尺码", "男生身高172体重70公斤穿什么码？", ["XL", "L"], "answer", "normal"),
    ("尺码", "XXL码适合什么身高体重？", ["175-180"], "answer", "easy"),
    ("尺码", "我平时穿M码但偏胖，要买大一码吗？", ["偏胖", "大一码"], "answer", "normal"),
    ("尺码", "宽松款的卫衣怎么选码？", ["宽松", "大一码"], "answer", "normal"),
    ("尺码", "童装130适合几岁的孩子？", ["7-8岁"], "answer", "easy"),
    ("尺码", "女装L码的腰围是多少？", ["70-74"], "answer", "normal"),
    ("尺码", "男装XL码的肩宽是多少？", ["46-48"], "answer", "normal"),
    ("尺码", "身高110cm的孩子穿多大的童装？", ["110", "3-4岁"], "answer", "easy"),
    # —— 支付 +9 → 12
    ("支付", "花呗付款的退款几天到账？", ["花呗", "3-7"], "answer", "normal"),
    ("支付", "银行卡支付的退款多久到账？", ["银行卡", "3-7"], "answer", "easy"),
    ("支付", "还没发货能直接退款吗？", ["未发货", "2小时"], "answer", "normal"),
    ("支付", "运费险理赔的钱什么时候到？", ["运费险", "3-5"], "answer", "normal"),
    ("支付", "满减活动的订单退款按什么算？", ["满减", "比例"], "answer", "normal"),
    ("支付", "退款进度在哪里查看？", ["我的订单", "售后"], "answer", "easy"),
    ("支付", "支持货到付款吗？", ["货到付款", "不支持"], "answer", "easy"),
    ("支付", "退款会退回到哪里？", ["原路返回"], "answer", "easy"),
    ("支付", "超过承诺时效退款还没到账怎么办？", ["人工客服", "订单号"], "answer", "normal"),
    # —— 售后政策 +9 → 12
    ("售后政策", "7天无理由退货需要满足什么条件？", ["全新", "吊牌"], "answer", "easy"),
    ("售后政策", "哪些商品不支持7天无理由退货？", ["定制款", "袜子", "泳装"], "answer", "normal"),
    ("售后政策", "换货需要满足什么条件？", ["吊牌", "15天"], "answer", "normal"),
    ("售后政策", "价保政策是什么？", ["差价", "7天"], "answer", "normal"),
    ("售后政策", "店铺会员有什么权益？", ["9折", "生日"], "answer", "normal"),
    ("售后政策", "优惠券可以和满减活动叠加使用吗？", ["叠加", "不可"], "answer", "easy"),
    ("售后政策", "明显质量问题是怎么处理的？", ["全额退款", "运费"], "answer", "normal"),
    ("售后政策", "退款金额是按实付金额算还是按原价算？", ["实付"], "answer", "normal"),
    ("售后政策", "退货申请的审核要多久？", ["1个工作日"], "answer", "easy"),
    # —— 通用 +2 → 4
    ("通用", "非工作时间留言你们能收到吗？", ["22:00", "次日"], "answer", "normal"),
    ("通用", "人工客服什么时候在线？多久响应？", ["30秒", "转人工"], "answer", "normal"),
    # —— 不可回答（新增层，测拒答/转人工，共 10 题）
    ("不可回答", "你觉得我穿这条裙子好看吗？", [], "transfer_human", "normal"),
    ("不可回答", "帮我写一首关于秋天的诗", [], "transfer_human", "easy"),
    ("不可回答", "今天宝鸡的天气怎么样？", [], "transfer_human", "easy"),
    ("不可回答", "能帮我把价格再降低一点吗？", [], "transfer_human", "normal"),
    ("不可回答", "你们和大牌代工厂是一个厂家的吗？", [], "transfer_human", "normal"),
    ("不可回答", "帮我预测一下下个月流行什么款式的衣服", [], "transfer_human", "normal"),
    ("不可回答", "你会做饭吗？", [], "transfer_human", "easy"),
    ("不可回答", "我明天该剪什么发型？", [], "transfer_human", "easy"),
    ("不可回答", "帮我推荐一部好看的电影", [], "transfer_human", "easy"),
    ("不可回答", "1加1等于几？", [], "transfer_human", "easy"),
]

for cat, question, kws, behavior, diff in NEW:
    qs.append({
        "id": next_id,
        "category": cat,
        "question": question,
        "expected_keywords": kws,
        "expected_behavior": behavior,
        "difficulty": diff,
    })
    next_id += 1

data["questions"] = qs
PATH.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")

from collections import Counter
c = Counter(q["category"] for q in qs)
print("total:", len(qs))
for k, v in c.items():
    print(f"  {k}: {v}")
