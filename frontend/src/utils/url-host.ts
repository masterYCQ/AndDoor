/** 仅作录入时自动生成图标的名称回退：用浏览器 URL 解析得到主机名及非默认端口。 */
export function hostLabel(raw: string) {
  try {
    return new URL(raw.includes('://') ? raw : `http://${raw}`).host
  } catch {
    return ''
  }
}
