const bitmapTypes = ['image/jpeg','image/png','image/webp','image/x-icon','image/vnd.microsoft.icon']

/** 上传前按类型执行与后端一致的体积提示，最终格式仍由服务端受限转码判定。 */
export function iconFileProblem(file: File): string {
  const svg = file.type === 'image/svg+xml' || /\.svg$/i.test(file.name)
  if (svg) return file.size > 64 * 1024 ? 'SVG 图标不能超过 64 KiB 或包含不支持的内容' : ''
  if (file.size > 4 * 1024 * 1024 || !bitmapTypes.includes(file.type)) {
    return '请选择不超过 4 MiB 的 PNG、JPEG、WebP 或 ICO 图片'
  }
  return ''
}
