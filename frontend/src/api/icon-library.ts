import { api } from './catalog'

export interface TeamIcon {
  id: string
  name: string
  image_url: string
  created_at: string
}

const record = (value: unknown): value is Record<string, unknown> =>
  !!value && typeof value === 'object' && !Array.isArray(value)

function parseTeamIcon(value: unknown): TeamIcon | null {
  if (!record(value) || typeof value.id !== 'string' || !/^[0-9a-f-]{36}$/.test(value.id) ||
      typeof value.name !== 'string' || !value.name.trim() || value.name.length > 40 ||
      typeof value.image_url !== 'string' || !/^\/api\/v1\/files\/[0-9a-f-]{36}$/.test(value.image_url) ||
      typeof value.created_at !== 'string' || !Number.isFinite(Date.parse(value.created_at))) return null
  return {id:value.id, name:value.name, image_url:value.image_url, created_at:value.created_at}
}

export async function listTeamIcons(signal: AbortSignal): Promise<TeamIcon[]> {
  const response = await api.get<{data:unknown}>('/icon-library', {signal})
  const data = response.data.data
  if (!record(data) || !Array.isArray(data.items) || data.items.length > 200) throw Error('团队图标库响应异常')
  const items: TeamIcon[] = []
  for (const raw of data.items) {
    const item = parseTeamIcon(raw)
    if (!item) throw Error('团队图标库条目异常')
    items.push(item)
  }
  return items
}

export async function addTeamIcon(name: string, file: File, key: string, signal: AbortSignal): Promise<string> {
  const response = await api.post<{data:unknown}>('/icon-library', file, {
    params:{name}, signal, timeout:30000,
    headers:{'Idempotency-Key':key, 'Content-Type':'application/octet-stream'},
  })
  const data = response.data.data
  if (!record(data) || typeof data.id !== 'string' || !/^[0-9a-f-]{36}$/.test(data.id)) {
    throw Error('无法确认团队图标保存结果，请刷新图标库核对')
  }
  return data.id
}

export async function removeTeamIcon(id: string, key: string, signal: AbortSignal): Promise<void> {
  await api.delete(`/icon-library/${encodeURIComponent(id)}`, {
    signal, headers:{'Idempotency-Key':key},
  })
}
