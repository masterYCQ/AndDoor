/** 从当前图表快照导出，移除指针位置及临时交互内容。 */
export async function trendImage(element: SVGSVGElement, format:'svg'|'png') {
  const copy = element.cloneNode(true)
  if (!(copy instanceof SVGSVGElement)) throw Error('无法复制趋势图')
  copy.querySelectorAll('[data-pointer]').forEach(node=>node.remove())
  copy.setAttribute('width', '900')
  copy.setAttribute('height', '360')
  const svg = new Blob([new XMLSerializer().serializeToString(copy)], {type:'image/svg+xml;charset=utf-8'})
  if (format === 'svg') return svg
  const url = URL.createObjectURL(svg)
  try {
    const image = new Image()
    image.src = url
    await image.decode()
    const canvas = document.createElement('canvas')
    canvas.width = 1800
    canvas.height = 720
    const context = canvas.getContext('2d')
    if (!context) throw Error('画布不可用')
    context.drawImage(image,0,0,canvas.width,canvas.height)
    return await new Promise<Blob>((resolve,reject) => canvas.toBlob(
      blob=>blob ? resolve(blob) : reject(Error('无法编码图片')), 'image/png'))
  } finally { URL.revokeObjectURL(url) }
}
