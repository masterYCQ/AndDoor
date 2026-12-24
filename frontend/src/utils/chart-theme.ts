/**
 * 统计中心图表共用的主题令牌与纯数据辅助。
 * 本模块只做类型引用，不导入 ECharts 运行时，可被统计面板直接引用而不会把图表库带入首屏分包。
 */

import type { EChartsCoreOption } from 'echarts/core'

export interface ChartTheme {
  dark: boolean
  animation: boolean
  page: string
  surface: string
  ink: string
  muted: string
  line: string
  series: readonly string[]
  sequential: readonly string[]
}

/** ECharts 配置对象；具体结构由各图表按注册的图表类型组装。 */
export type ChartOption = EChartsCoreOption

const LIGHT: Pick<ChartTheme, 'page' | 'surface' | 'ink' | 'muted' | 'line' | 'series' | 'sequential'> = {
  page: '#f7f6f0',
  surface: '#fffef9',
  ink: '#20221f',
  muted: '#606259',
  line: '#d6d6cc',
  series: ['#257de0', '#f47230', '#00b894', '#f2a600', '#ee7fac', '#008a17', '#6a4ce2', '#ec4647'],
  sequential: ['#eef4fc', '#cce3fd', '#9dc8f7', '#6aabf1', '#338ced', '#1757ac'],
}

/** 深色模式的系列与顺序色带单独选阶，而不是在浅色上自动翻转。 */
const DARK: Pick<ChartTheme, 'page' | 'surface' | 'ink' | 'muted' | 'line' | 'series' | 'sequential'> = {
  page: '#181916',
  surface: '#22241f',
  ink: '#f3f2ea',
  muted: '#b9bcb1',
  line: '#404239',
  series: ['#338ced', '#e76624', '#00a888', '#d28e05', '#e24d8b', '#0aac23', '#9887ef', '#eb6263'],
  sequential: ['#252c38', '#1b3f68', '#1b64be', '#257de0', '#84b9f3'],
}

function hexChannel(value: number): string {
  return Math.max(0, Math.min(255, Math.round(value))).toString(16).padStart(2, '0')
}

/** 把浏览器计算后的 rgb()/color(srgb …)/#hex 统一为 #rrggbb；canvas 与 ECharts 对 color() 语法的兼容性不一致。 */
export function cssColorToHex(value: string, fallback: string): string {
  const text = value.trim().toLowerCase()
  const hex = /^#([0-9a-f]{3}|[0-9a-f]{6})$/.exec(text)
  if (hex) {
    const digits = hex[1]
    return digits.length === 3 ? `#${[...digits].map(digit => digit + digit).join('')}` : `#${digits}`
  }
  const rgb = /^rgba?\(\s*([\d.]+)[,\s]+([\d.]+)[,\s]+([\d.]+)/.exec(text)
  if (rgb) {
    return `#${hexChannel(Number(rgb[1]))}${hexChannel(Number(rgb[2]))}${hexChannel(Number(rgb[3]))}`
  }
  const srgb = /^color\(srgb\s+([\d.]+)\s+([\d.]+)\s+([\d.]+)/.exec(text)
  if (srgb) {
    return `#${hexChannel(Number(srgb[1]) * 255)}${hexChannel(Number(srgb[2]) * 255)}${hexChannel(Number(srgb[3]) * 255)}`
  }
  return fallback
}

function readVariable(doc: Document, name: string, fallback: string): string {
  if (!doc.body) return fallback
  const probe = doc.createElement('span')
  probe.style.position = 'absolute'
  probe.style.visibility = 'hidden'
  probe.style.pointerEvents = 'none'
  probe.style.color = `var(${name}, ${fallback})`
  doc.body.appendChild(probe)
  const computed = doc.defaultView?.getComputedStyle(probe).color ?? ''
  probe.remove()
  return cssColorToHex(computed, fallback)
}

/** 读取当前深浅主题的 CSS 变量令牌；非浏览器环境退回到内置色阶。 */
export function readChartTheme(dark: boolean, animation: boolean, doc?: Document): ChartTheme {
  const preset = dark ? DARK : LIGHT
  const target = doc ?? (typeof document === 'undefined' ? undefined : document)
  if (!target || !target.body) return { dark, animation, ...preset }
  return {
    dark,
    animation,
    page: readVariable(target, '--paper', preset.page),
    surface: readVariable(target, '--panel', preset.surface),
    ink: readVariable(target, '--ink', preset.ink),
    muted: readVariable(target, '--muted', preset.muted),
    line: readVariable(target, '--line', preset.line),
    series: preset.series,
    sequential: preset.sequential,
  }
}

const ENTITIES: Record<string, string> = { '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' }

/** 转义图表提示中的业务文本，避免站点或分类名称被当作 HTML 解析。 */
export function escapeChartHtml(value: string): string {
  return value.replace(/[&<>"']/g, character => ENTITIES[character] ?? character)
}

/** 从 ECharts 回调参数中安全读取字段，不信任外部对象形状。 */
export function readParamField(source: unknown, key: string): unknown {
  return typeof source === 'object' && source !== null ? Reflect.get(source, key) : undefined
}

/** 图表事件交给业务层的点信息，用于联动提示或点击。 */
export interface ChartPoint {
  name: string
  seriesName: string
  dataIndex: number
  value: unknown
}

/** 校验 ECharts 事件参数；缺少数据索引的事件不会触发业务联动。 */
export function readChartPoint(source: unknown): ChartPoint | null {
  const dataIndex = readParamField(source, 'dataIndex')
  if (typeof dataIndex !== 'number' || !Number.isInteger(dataIndex) || dataIndex < 0) return null
  const name = readParamField(source, 'name')
  const seriesName = readParamField(source, 'seriesName')
  return {
    name: typeof name === 'string' ? name : '',
    seriesName: typeof seriesName === 'string' ? seriesName : '',
    dataIndex,
    value: readParamField(source, 'value'),
  }
}

/** 星期与小时热力图的单格数据，数组依次为小时、星期索引（周一为 0）与访问次数。 */
export interface HeatCell {
  hour: number
  day: number
  visits: number
}

/** 校验热力图事件值，非法数据不会写入提示或联动文本。 */
export function readHeatCell(value: unknown): HeatCell | null {
  if (!Array.isArray(value) || value.length < 3) return null
  const hour: unknown = value[0]
  const day: unknown = value[1]
  const visits: unknown = value[2]
  if (typeof hour !== 'number' || typeof day !== 'number' || typeof visits !== 'number') return null
  if (!Number.isInteger(hour) || !Number.isInteger(day) || hour < 0 || hour > 23 || day < 0 || day > 6) return null
  if (!Number.isFinite(visits) || visits < 0) return null
  return { hour, day, visits }
}
