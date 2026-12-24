import { randomId } from '../utils/random-id'
import { api } from './catalog'

export const policyKinds = {
  refresh: '网站信息刷新',
  cover: '批量生成封面',
  import: '批量导入',
  integrity: '文件完整性检查',
} as const
export type PolicyKind = keyof typeof policyKinds

export interface TaskKindPolicy {
  concurrency: number
  timeout_seconds: number
  retries: number
}

export interface TaskPolicies {
  version: number
  policies: Record<PolicyKind, TaskKindPolicy>
}

function parsePolicy(value: unknown): TaskKindPolicy | null {
  if (!value || typeof value !== 'object' ||
      !('concurrency' in value) || typeof value.concurrency !== 'number' ||
      !Number.isSafeInteger(value.concurrency) || value.concurrency < 1 || value.concurrency > 4 ||
      !('timeout_seconds' in value) || typeof value.timeout_seconds !== 'number' ||
      !Number.isSafeInteger(value.timeout_seconds) || value.timeout_seconds < 2 || value.timeout_seconds > 600 ||
      !('retries' in value) || typeof value.retries !== 'number' ||
      !Number.isSafeInteger(value.retries) || value.retries < 0 || value.retries > 3) return null
  return {concurrency:value.concurrency, timeout_seconds:value.timeout_seconds, retries:value.retries}
}

/** 运行时核对每类策略完整且处于服务端允许范围，再交给界面编辑。 */
export function parseTaskPolicies(value: unknown): TaskPolicies {
  if (!value || typeof value !== 'object' || !('version' in value) || typeof value.version !== 'number' ||
      !Number.isSafeInteger(value.version) || value.version < 0 ||
      !('policies' in value) || !value.policies || typeof value.policies !== 'object') {
    throw Error('执行策略响应异常')
  }
  const policies = {} as Record<PolicyKind, TaskKindPolicy>
  for (const kind of Object.keys(policyKinds) as PolicyKind[]) {
    const item = Reflect.get(value.policies, kind)
    const parsed = parsePolicy(item)
    if (!parsed) throw Error('执行策略响应异常')
    policies[kind] = parsed
  }
  return {version:value.version, policies}
}

export async function readTaskPolicies(signal: AbortSignal): Promise<TaskPolicies> {
  const response = await api.get<{data:unknown}>('/task-policies', {signal})
  return parseTaskPolicies(response.data.data)
}

export async function saveTaskPolicies(value: TaskPolicies, signal: AbortSignal): Promise<TaskPolicies> {
  const response = await api.put<{data:unknown}>('/task-policies', value, {
    signal, headers:{'Idempotency-Key':randomId()},
  })
  return parseTaskPolicies(response.data.data)
}
