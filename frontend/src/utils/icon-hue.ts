const SAMPLE_SIDE = 20
const BUCKETS = 24

/** 用透明度和色差加权，避免白底、阴影及细小噪点主导封面色相。 */
export function dominantHue(pixels: Uint8ClampedArray): number | undefined {
  const weights = new Float64Array(BUCKETS)
  for (let i = 0; i + 3 < pixels.length; i += 4) {
    const r = pixels[i], g = pixels[i + 1], b = pixels[i + 2], alpha = pixels[i + 3]
    const max = Math.max(r, g, b)
    const delta = max - Math.min(r, g, b)
    if (alpha < 64 || delta < 24) continue
    const sector = max === r ? (g - b) / delta : max === g ? 2 + (b - r) / delta : 4 + (r - g) / delta
    const bucket = Math.round((sector + 6) * BUCKETS / 6) % BUCKETS
    weights[bucket] += delta * alpha
  }
  const peak = Math.max(...weights)
  if (peak) return weights.indexOf(peak) * 360 / BUCKETS
}

/** 复用已加载的图标，不为取色发起额外请求。画布不可读时保留原配色。 */
export function sampleIcon(image: HTMLImageElement) {
  const canvas = document.createElement('canvas')
  canvas.width = canvas.height = SAMPLE_SIDE
  const context = canvas.getContext('2d')
  if (!context) return
  try {
    context.drawImage(image, 0, 0, SAMPLE_SIDE, SAMPLE_SIDE)
    return dominantHue(context.getImageData(0, 0, SAMPLE_SIDE, SAMPLE_SIDE).data)
  } catch (cause) {
    if (!(cause instanceof DOMException)) throw cause
    return undefined
  }
}
