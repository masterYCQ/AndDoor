export const templates = {
  arch:'拱门', landscape:'远山', geometry:'极简几何', poster:'大字体海报',
  swiss:'瑞士平面', liquid:'液态渐变', metal:'金属雕塑', glass:'玻璃拟态',
  cube:'3D 立体', grain:'噪点纹理', abstract:'抽象艺术', grid:'科技网格',
}
function isTemplate(value:unknown): value is keyof typeof templates {
  return typeof value === 'string' && Object.hasOwn(templates, value)
}
const allStyles = Object.keys(templates).filter(isTemplate)
export const paletteLabels = { ink: '深色', tone: '主色', light: '浅色', accent: '强调色' }
export type Palette = Record<keyof typeof paletteLabels, string>

function isPalette(value: unknown): value is Palette {
  if (!value || typeof value !== 'object' || Object.keys(value).length !== 4) return false
  return Object.entries(value).every(([key, color]) => Object.hasOwn(paletteLabels, key) &&
    typeof color === 'string' && /^#[0-9a-fA-F]{6}$/.test(color))
}

/** 按 HSL 的色轮分量换算为颜色选择器接受的 RGB 十六进制值。 */
function hexColor(hue: number, saturation: number, lightness: number) {
  const amplitude = saturation * Math.min(lightness, 1 - lightness)
  return '#' + [0, 8, 4].map(offset => {
    const k = (offset + hue / 30) % 12
    const value = lightness - amplitude * Math.max(-1, Math.min(k - 3, 9 - k, 1))
    return Math.round(255 * value).toString(16).padStart(2, '0')
  }).join('')
}

/** 将当前自动配色复制到可独立编辑的色板。 */
export function paletteFor(hue: number): Palette {
  return {
    ink: hexColor(hue, 0.50, 0.16), tone: hexColor(hue, 0.72, 0.57),
    light: hexColor(hue + 38, 0.88, 0.89), accent: hexColor(hue + 155, 0.84, 0.65),
  }
}

export interface Cover {
  palette?: Palette
  revision: 1
  template: keyof typeof templates
  seed: number
  hue: number
  initial: string
  locked: boolean
}

/** 从目录或旧缓存恢复受限参数，不把未经校验的字符串写入 SVG。 */
export function parseCover(raw?: string | null): Cover | undefined {
  if (!raw || raw.length > 512) return undefined
  try {
    const value: unknown = JSON.parse(raw)
    if (!value || typeof value !== 'object' || !('revision' in value) || value.revision !== 1 ||
      !('template' in value) || !('seed' in value) || !('hue' in value) || !('initial' in value) || !('locked' in value)) return undefined
    const { template, seed, hue, initial, locked } = value
    if (!isTemplate(template)) return undefined
    if (typeof seed !== 'number' || !Number.isInteger(seed) || seed < 0 || seed > 0xffffffff ||
      typeof hue !== 'number' || !Number.isInteger(hue) || hue < 0 || hue > 359 ||
      typeof initial !== 'string' || !initial || Array.from(initial).length > 4 || typeof locked !== 'boolean') return undefined
    const cover: Cover = { revision:1, template, seed, hue, initial, locked }
    if ('palette' in value && value.palette != null) {
      if (!isPalette(value.palette)) return undefined
      cover.palette = value.palette
    }
    return cover
  } catch { return undefined }
}

/** 重新生成时保护手动图片、锁定配置和无法识别的历史配置。 */
export function canGenerateCover(site: {cover?:string | null; cover_image?:string | null}) {
  return !site.cover_image && (!site.cover || parseCover(site.cover)?.locked === false)
}

/** 自动封面根据名称与分类稳定生成，显式保存后由快照固定图案。 */
export function automaticCover(name:string, category:string, seed = 0, iconHue?: number): Cover {
  let hash = 2166136261
  for (const letter of `${category}\0${name}\0${seed}`) {
    hash = Math.imul(hash ^ (letter.codePointAt(0) ?? 0), 16777619) >>> 0
  }
  // 默认构图沿用初版模板顺序，只有主动重新生成时使用扩充的模板池。
  const styles = seed === 0 ? ['arch','landscape','geometry','poster'] as const : allStyles
  return { revision:1, template:styles[(hash >>> 9) % styles.length], seed:hash, hue:iconHue ?? hash % 360,
    initial:Array.from(name.trim())[0]?.toUpperCase() || '门', locked:false }
}
