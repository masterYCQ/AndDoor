/** 共享图片只允许同源文件接口的标准 UUID 路径。 */
export function isCoverImage(value: unknown): value is string {
  return typeof value === 'string' && /^\/api\/v1\/files\/[a-f0-9]{8}-(?:[a-f0-9]{4}-){3}[a-f0-9]{12}$/.test(value)
}
