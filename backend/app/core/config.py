"""应用配置模块 - 从环境变量读取配置"""
from pydantic_settings import BaseSettings


class Settings(BaseSettings):
  """全局配置类"""

  # 数据库
  DATABASE_URL: str = "sqlite:///./xiaoyun.db"

  # JWT 认证
  JWT_SECRET: str = "change-this-secret"
  JWT_ALGORITHM: str = "HS256"
  JWT_EXPIRE_MINUTES: int = 1440  # 24小时

  # 智谱 AI（对话）
  LLM_API_KEY: str = ""
  LLM_BASE_URL: str = "https://open.bigmodel.cn/api/paas/v4"
  EMBEDDING_MODEL: str = "embedding-3"
  EMBEDDING_DIM: int = 2048
  LLM_MODEL: str = "glm-4-flash"

  # 向量模型可以独立于对话模型配置（2026-11-06 新增）
  #
  # 为什么拆开：智谱 embedding 额度耗尽（错误码 1113）后，整条向量检索就废了；
  # 但对话模型还好好的。原来两者共用 LLM_API_KEY / LLM_BASE_URL，
  # 想换一家 embedding 就得连对话一起换。
  # 现在留空 = 继续用上面的 LLM_*；填了就用填的（如火山方舟豆包）。
  # 注意 EMBEDDING_DIM 必须与所选模型一致，改了要重建索引，否则 FAISS 加载会报维度不匹配。
  EMBEDDING_API_KEY: str = ""
  EMBEDDING_BASE_URL: str = ""
  # 向量接口形态（2026-11-06 实测踩坑后新增）：
  #   "openai"      → POST /embeddings，data 是数组，一次可批量 64 条（智谱就是这样）
  #   "multimodal"  → POST /embeddings/multimodal，data 是单个对象，一次只出一个向量
  # 为什么必须区分：火山方舟的文本向量模型（doubao-embedding-large-text-*）
  # 在这个账号下 100% 返回 404（未开放），唯一能用的是多模态向量模型
  # doubao-embedding-vision-251215，而它**只认 /embeddings/multimodal 端点**，
  # 用标准 /embeddings 调它照样 404。报错信息是「模型不存在或无权访问」，
  # 看起来像没开通，实际是端点不匹配——不区分就会一直以为账号没开权限。
  EMBEDDING_API_STYLE: str = "openai"

  @property
  def embedding_api_key(self) -> str:
    return self.EMBEDDING_API_KEY or self.LLM_API_KEY

  @property
  def embedding_base_url(self) -> str:
    return (self.EMBEDDING_BASE_URL or self.LLM_BASE_URL).rstrip("/")

  # 买家端默认租户
  DEFAULT_COMPANY_ID: int = 1

  # 检索先行开关（2026-11-06）
  # 开启后：明确不是「查订单 / 办退款 / 查物流」的问题，直接先检索知识库再作答，
  #         跳过「让模型决定要不要查资料」的那一轮 function calling。
  # 为什么要跳：实测决策轮 2.3s + 生成轮首 token 1.85s = 首字 4.1s，而决策轮
  #             在咨询类问题上 100% 只会产出 search_policy 一个动作，属于纯开销。
  # 为什么做成开关：它会改变「模型原本直接答」那部分问题的行为，必须能用
  #                 同一套题库 A/B 对比，而不是拍脑袋上线。
  FAST_POLICY_ROUTE: bool = True

  # FAISS 索引存储目录
  FAISS_DATA_DIR: str = "./data/faiss"

  class Config:
    env_file = ".env"
    case_sensitive = True


settings = Settings()
