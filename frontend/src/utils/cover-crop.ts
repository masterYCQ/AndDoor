const MAX_BYTES = 4 * 1024 * 1024
const MAX_PIXELS = 12_000_000
const MAX_SIDE = 1280
const INVALID = '请选择有效的静态 PNG、JPEG 或 WebP 图片'

function checkSize(width: number, height: number) {
  if (!width || !height || width * height > MAX_PIXELS) throw Error('图片尺寸无效或超过 1200 万像素')
}

// 在交给浏览器解码前读取位图尺寸，拒绝动画和不支持的容器。
function inspect(data: DataView) {
  const u8 = (i: number) => data.getUint8(i)
  const u32 = (i: number) => data.getUint32(i)
  if (u32(0) === 0x89504e47 && u32(4) === 0x0d0a1a0a && u32(12) === 0x49484452) {
    checkSize(u32(16), u32(20))
    for (let i = 8; i + 12 <= data.byteLength; i += u32(i) + 12) {
      if (u32(i + 4) === 0x6163544c) throw Error(INVALID)
      if (u32(i + 4) === 0x49444154) return
    }
  } else if (data.getUint16(0) === 0xffd8) {
    let i = 2
    while (i < data.byteLength && u8(i) === 0xff) {
      while (u8(i) === 0xff) i++
      const marker = u8(i++)
      const length = data.getUint16(i)
      if (length < 2 || marker === 0xda || i + length > data.byteLength) break
      if ([0xc0, 0xc1, 0xc2].includes(marker)) return checkSize(data.getUint16(i + 5), data.getUint16(i + 3))
      i += length
    }
  } else if (u32(0) === 0x52494646 && u32(8) === 0x57454250) {
    for (let i = 12; i + 8 <= data.byteLength;) {
      const size = data.getUint32(i + 4, true)
      const tag = u32(i)
      if (tag === 0x56503858) {
        if (u8(i + 8) & 2) throw Error(INVALID)
        checkSize(1 + (data.getUint32(i + 12, true) & 0xffffff), 1 + (data.getUint32(i + 14, true) >>> 8))
      }
      if (tag === 0x56503820) return checkSize(data.getUint16(i + 14, true) & 0x3fff, data.getUint16(i + 16, true) & 0x3fff)
      if (tag === 0x5650384c) {
        const bits = data.getUint32(i + 9, true)
        return checkSize(1 + (bits & 0x3fff), 1 + ((bits >>> 14) & 0x3fff))
      }
      i += 8 + size + (size % 2)
    }
  }
  throw Error(INVALID)
}

/** 只在本地解码，调用方在替换图片和卸载时释放位图。 */
export async function openCover(file: File) {
  if (!file.size || file.size > MAX_BYTES) throw Error('请选择不超过 4 MiB 的图片')
  try {
    inspect(new DataView(await file.arrayBuffer()))
    const image = await createImageBitmap(file)
    if (image.width * image.height > MAX_PIXELS) {
      image.close()
      throw Error('图片超过 1200 万像素')
    }
    return image
  } catch (cause) {
    if (cause instanceof RangeError || cause instanceof DOMException) throw Error(INVALID, { cause })
    throw cause
  }
}

/** 按剩余可移动距离定位，预览画布也是唯一的上传来源。 */
export function drawCover(canvas: HTMLCanvasElement, image: ImageBitmap, crop: { ratio:number; zoom:number; x:number; y:number }) {
  const width = Math.max(1, Math.floor(Math.min(image.width, image.height * crop.ratio) * 100 / crop.zoom))
  const height = Math.max(1, Math.min(image.height, Math.round(width / crop.ratio)))
  const left = Math.round((image.width - width) * crop.x / 100)
  const top = Math.round((image.height - height) * crop.y / 100)
  canvas.width = Math.min(MAX_SIDE, width)
  canvas.height = Math.max(1, Math.round(height * canvas.width / width))
  const context = canvas.getContext('2d')
  if (!context) throw Error('当前浏览器无法生成封面预览')
  context.fillStyle = 'white'
  context.fillRect(0, 0, canvas.width, canvas.height)
  context.drawImage(image, left, top, width, height, 0, 0, canvas.width, canvas.height)
}

/** 重新编码可见像素，去掉原图附带的元数据。 */
export function encodeCover(canvas: HTMLCanvasElement) {
  return new Promise<Blob>((resolve, reject) => canvas.toBlob(blob => {
    if (blob?.size && blob.size <= MAX_BYTES) resolve(blob)
    else reject(Error('封面编码失败，请调整裁剪范围'))
  }, 'image/webp', 0.94))
}
