export const fallbackIconStyles = {
  initial: '首字',
  gradient: '渐变首字',
  han: '中文双字',
  glass: '玻璃',
  metal: '金属',
  raised: '立体',
  geometry: '几何',
  category: '分类图标',
} as const

export type FallbackIconStyle = keyof typeof fallbackIconStyles

/** 读取浏览器偏好时只接受内置样式。 */
export function isFallbackIconStyle(value: unknown): value is FallbackIconStyle {
  return typeof value === 'string' && Object.hasOwn(fallbackIconStyles, value)
}

/** 中文双字只取开头的连续汉字，其他名称仍显示一个完整字符。 */
export function fallbackIconText(name: string, style: FallbackIconStyle): string {
  const normalized = name.trim()
  if (style === 'han') {
    const han = /^\p{Script=Han}{1,2}/u.exec(normalized)
    if (han) return han[0]
  }
  return Array.from(normalized)[0]?.toLocaleUpperCase() || '门'
}

/** 为自定义不透明背景选择对比度更高的黑色或白色文字。 */
export function iconForeground(background: string): 'black' | 'white' {
  const rgb = [1, 3, 5].map(offset => Number.parseInt(background.slice(offset, offset + 2), 16) / 255)
  const channels = rgb.map(channel => channel <= 0.04045
    ? channel / 12.92 : ((channel + 0.055) / 1.055) ** 2.4)
  const luminance = channels[0] * 0.2126 + channels[1] * 0.7152 + channels[2] * 0.0722
  return luminance >= Math.sqrt(0.0525) - 0.05 ? 'black' : 'white'
}
