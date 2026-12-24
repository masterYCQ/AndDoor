import { openCover } from './cover-crop'

export const brandSizes = { logo: 96, favicon: 48 }
export type BrandKey = keyof typeof brandSizes

/** 只提交固定尺寸的 RGBA 像素，保留透明背景，去掉文件元数据与其余内容。 */
export async function brandPixels(file: File, key: BrandKey) {
  const image = await openCover(file)
  try {
    const canvas = document.createElement('canvas')
    const side = brandSizes[key]
    canvas.width = canvas.height = side
    const context = canvas.getContext('2d')
    if (!context) throw Error('当前浏览器无法生成站点标识')
    const scale = side / Math.max(image.width, image.height)
    const width = image.width * scale, height = image.height * scale
    context.imageSmoothingQuality = 'high'
    context.drawImage(image, (side-width)/2, (side-height)/2, width, height)
    const pixels = context.getImageData(0, 0, side, side).data
    if (!pixels.some((v,i) => i % 4 === 3 && v > 0)) throw Error('图片完全透明，请选择可见的标识')
    return btoa(String.fromCharCode(...pixels))
  } finally { image.close() }
}

/** 仅允许空值或固定长度的像素块，禁止把共享设置当作地址或 SVG 使用。 */
export function validBrand(value: unknown, key: BrandKey): value is string {
  return value === '' || (typeof value === 'string' && value.length === brandSizes[key] ** 2 * 16 / 3 && /^[A-Za-z0-9+/]+$/.test(value))
}

/** 从已校验的像素生成本机 PNG，浏览器不会访问第三方标识地址。 */
export function brandUrl(value: string | undefined, key: BrandKey) {
  if (!value || !validBrand(value,key)) return ''
  const canvas = document.createElement('canvas')
  const side = brandSizes[key]
  canvas.width = canvas.height = side
  const context = canvas.getContext('2d')
  if (!context) return ''
  const image = context.createImageData(side, side)
  const bytes = atob(value)
  for (let i = 0; i < bytes.length; i++) image.data[i] = bytes.charCodeAt(i)
  context.putImageData(image,0,0)
  return canvas.toDataURL('image/png')
}
