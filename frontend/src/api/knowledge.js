import api from './client'

/** 获取知识库文档列表 */
export const listDocs = (category) =>
  api.get('/api/knowledge/', { params: category ? { category } : {} })

/** 创建文档 */
export const createDoc = (data) => api.post('/api/knowledge/', data)

/** 获取文档详情 */
export const getDoc = (id) => api.get(`/api/knowledge/${id}`)

/** 更新文档 */
export const updateDoc = (id, data) => api.put(`/api/knowledge/${id}`, data)

/** 删除文档 */
export const deleteDoc = (id) => api.delete(`/api/knowledge/${id}`)

/** RAG 知识检索 */
export const searchKnowledge = (query, topK = 5) =>
  api.post('/api/knowledge/search', { query, top_k: topK })

/** 重建全部索引 */
export const reindexAll = () => api.post('/api/knowledge/reindex')

/** 获取知识缺口列表 */
export const listGaps = (status) =>
  api.get('/api/knowledge/gaps', { params: status ? { status_filter: status } : {} })

/** 解决知识缺口（默认写入知识库） */
export const resolveGap = (id, suggested_answer, create_doc = true) =>
  api.post(`/api/knowledge/gaps/${id}/resolve`, { suggested_answer, create_doc })

/** 忽略知识缺口 */
export const ignoreGap = (id) => api.post(`/api/knowledge/gaps/${id}/ignore`)

/** 批量忽略知识缺口（不传 ids = 全部待处理） */
export const batchIgnoreGaps = (ids = []) =>
  api.post('/api/knowledge/gaps/batch-ignore', { gap_ids: ids })

/** 上传 txt/md 文档 */
export const uploadDoc = (file, category = '通用') => {
  const form = new FormData()
  form.append('file', file)
  return api.post(`/api/knowledge/upload?category=${encodeURIComponent(category)}`, form, {
    headers: { 'Content-Type': 'multipart/form-data' },
  })
}
