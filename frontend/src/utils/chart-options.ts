/**
 * 统计图表的配置构建（纯函数，不包含 ECharts 运行时）。
 * 颜色仅来自主题令牌与经校验的系列顺序，不在模板中散落硬编码色值。
 */

import { escapeChartHtml, readParamField, type ChartOption, type ChartTheme } from './chart-theme'

export interface TrendInput {
  rows: { day: string; visits: number; previous: number }[]
  unit: string
  range: string
  category: string
  website: string
  theme: ChartTheme
}

/** 趋势对比图：本期实线与上期虚线，与原生 SVG 导出保持同一数据口径。 */
export function trendChartOption(input: TrendInput): ChartOption {
  const { rows, unit, range, category, website, theme } = input
  const currentTotal = rows.reduce((sum, row) => sum + row.visits, 0)
  const previousTotal = rows.reduce((sum, row) => sum + row.previous, 0)
  const scope = `${category ? '指定分类' : '全部分类'} · ${website ? '指定网站' : '全部网站'}`
  const currentColor = theme.series[0]
  const previousColor = theme.series[1]
  return {
    animation: theme.animation,
    animationDuration: 360,
    animationDurationUpdate: 260,
    textStyle: { fontFamily: 'system-ui, sans-serif' },
    title: {
      text: `访问次数 · 按${unit}汇总`,
      subtext: `${range} · 北京时间 · ${scope} · 本期合计 ${currentTotal} · 上期合计 ${previousTotal}`,
      left: 16,
      top: 12,
      itemGap: 6,
      textStyle: { color: theme.ink, fontSize: 16, fontWeight: 'bold' },
      subtextStyle: { color: theme.muted, fontSize: 12 },
    },
    legend: {
      top: 14,
      right: 16,
      itemWidth: 18,
      itemHeight: 8,
      textStyle: { color: theme.muted },
      data: [
        { name: '本期', itemStyle: { color: currentColor } },
        { name: '上期', itemStyle: { color: previousColor } },
      ],
    },
    grid: { left: 20, right: 28, top: 92, bottom: 18, containLabel: true },
    tooltip: {
      trigger: 'axis',
      confine: true,
      appendToBody: false,
      backgroundColor: theme.surface,
      borderColor: theme.line,
      textStyle: { color: theme.ink },
      axisPointer: { type: 'line', lineStyle: { color: theme.muted } },
    },
    xAxis: {
      type: 'category',
      boundaryGap: rows.length <= 1,
      data: rows.map(row => row.day),
      axisLabel: { color: theme.muted, hideOverlap: true },
      axisLine: { lineStyle: { color: theme.line } },
      axisTick: { show: false },
    },
    yAxis: {
      type: 'value',
      min: 0,
      splitNumber: 4,
      axisLabel: { color: theme.muted },
      splitLine: { lineStyle: { color: theme.line } },
    },
    series: [
      {
        name: '本期',
        type: 'line',
        data: rows.map(row => row.visits),
        showSymbol: rows.length <= 31,
        symbol: 'circle',
        symbolSize: 8,
        lineStyle: { width: 2, color: currentColor, cap: 'round', join: 'round' },
        itemStyle: { color: currentColor, borderColor: theme.surface, borderWidth: 2 },
        emphasis: { focus: 'series' },
        z: 3,
      },
      {
        name: '上期',
        type: 'line',
        data: rows.map(row => row.previous),
        showSymbol: rows.length <= 31 && rows.some(row => row.previous > 0),
        symbol: 'circle',
        symbolSize: 8,
        lineStyle: { width: 2, type: 'dashed', color: previousColor, cap: 'round', join: 'round' },
        itemStyle: { color: previousColor, borderColor: theme.surface, borderWidth: 2 },
        emphasis: { focus: 'series' },
        z: 2,
      },
    ],
  }
}

export interface CategorySeriesInput {
  dates: string[]
  series: { name: string; values: number[]; colorIndex: number }[]
  theme: ChartTheme
}

function categoryBase(input: CategorySeriesInput, bar: boolean): ChartOption {
  const { dates, series, theme } = input
  return {
    animation: theme.animation,
    animationDuration: 360,
    animationDurationUpdate: 260,
    textStyle: { fontFamily: 'system-ui, sans-serif' },
    legend: {
      type: 'scroll',
      top: 0,
      left: 0,
      right: 0,
      itemWidth: 14,
      itemHeight: 8,
      textStyle: { color: theme.muted },
      data: series.map(item => item.name),
    },
    grid: { left: 8, right: 16, top: 44, bottom: 8, containLabel: true },
    tooltip: {
      trigger: 'axis',
      confine: true,
      appendToBody: false,
      backgroundColor: theme.surface,
      borderColor: theme.line,
      textStyle: { color: theme.ink },
      axisPointer: { type: bar ? 'shadow' : 'line', lineStyle: { color: theme.muted } },
    },
    xAxis: {
      type: 'category',
      boundaryGap: bar,
      data: dates,
      axisLabel: { color: theme.muted, hideOverlap: true },
      axisLine: { lineStyle: { color: theme.line } },
      axisTick: { show: false },
    },
    yAxis: {
      type: 'value',
      min: 0,
      minInterval: 1,
      splitNumber: 4,
      axisLabel: { color: theme.muted },
      splitLine: { lineStyle: { color: theme.line } },
    },
  }
}

/** 分类每日访问次数对比：最多三个分类的折线，与既有表格同一序列。 */
export function categoryVisitOption(input: CategorySeriesInput): ChartOption {
  const { dates, series, theme } = input
  return {
    ...categoryBase(input, false),
    series: series.map(item => {
      const color = theme.series[item.colorIndex % theme.series.length]
      return {
        name: item.name,
        type: 'line',
        data: item.values,
        showSymbol: dates.length <= 31,
        symbol: 'circle',
        symbolSize: 8,
        lineStyle: { width: 2, color, cap: 'round', join: 'round' },
        itemStyle: { color, borderColor: theme.surface, borderWidth: 2 },
        emphasis: { focus: 'series' },
      }
    }),
  }
}

/** 分类每日新增网站数对比：最多三个分类的分组柱状，柱顶圆角、柱宽受限。 */
export function categoryAddedOption(input: CategorySeriesInput): ChartOption {
  const { dates, series, theme } = input
  return {
    ...categoryBase(input, true),
    series: series.map(item => {
      const color = theme.series[item.colorIndex % theme.series.length]
      return {
        name: item.name,
        type: 'bar',
        data: item.values,
        barMaxWidth: 16,
        barGap: '16%',
        itemStyle: { color, borderRadius: [4, 4, 0, 0] },
        emphasis: { focus: 'series', itemStyle: { color } },
      }
    }),
  }
}

export interface DailyRankingInput {
  names: string[]
  visits: number[]
  theme: ChartTheme
}

/** 横向条形排行：按名次自上而下，条端只标一个访问次数。用于当日排行与团队热门。 */
export function rankingChartOption(input: DailyRankingInput): ChartOption {
  const { names, visits, theme } = input
  return {
    animation: theme.animation,
    animationDuration: 360,
    animationDurationUpdate: 260,
    textStyle: { fontFamily: 'system-ui, sans-serif' },
    grid: { left: 8, right: 52, top: 8, bottom: 8, containLabel: true },
    tooltip: {
      trigger: 'item',
      confine: true,
      appendToBody: false,
      backgroundColor: theme.surface,
      borderColor: theme.line,
      textStyle: { color: theme.ink },
      formatter: (params: unknown) => {
        const index = readParamField(params, 'dataIndex')
        if (typeof index !== 'number' || !Number.isInteger(index) || index < 0 || index >= names.length) return ''
        return `${escapeChartHtml(names[index])} · ${visits[index]} 次`
      },
    },
    xAxis: {
      type: 'value',
      min: 0,
      minInterval: 1,
      axisLabel: { color: theme.muted },
      splitLine: { lineStyle: { color: theme.line } },
    },
    yAxis: {
      type: 'category',
      inverse: true,
      data: names,
      axisLabel: { color: theme.ink, width: 96, overflow: 'truncate', fontSize: 12 },
      axisLine: { lineStyle: { color: theme.line } },
      axisTick: { show: false },
    },
    series: [
      {
        name: '访问次数',
        type: 'bar',
        data: visits,
        barMaxWidth: 16,
        itemStyle: { color: theme.series[0], borderRadius: [0, 4, 4, 0] },
        label: {
          show: true,
          position: 'right',
          color: theme.ink,
          fontSize: 12,
          formatter: (params: unknown) => {
            const index = readParamField(params, 'dataIndex')
            return typeof index === 'number' && Number.isInteger(index) && index >= 0 && index < visits.length
              ? String(visits[index])
              : ''
          },
        },
        emphasis: { focus: 'series' },
      },
    ],
  }
}

export interface WeekdayHeatInput {
  heat: number[][]
  days: readonly string[]
  theme: ChartTheme
}

/** 星期与小时热力图：7×24 网格，单色顺序色带表示访问多少。 */
export function weekdayHeatOption(input: WeekdayHeatInput): ChartOption {
  const { heat, days, theme } = input
  const data: [number, number, number][] = heat.flatMap((row, day) =>
    row.map((visits, hour): [number, number, number] => [hour, day, visits]),
  )
  const peak = Math.max(1, ...data.map(cell => cell[2]))
  return {
    animation: theme.animation,
    animationDuration: 320,
    animationDurationUpdate: 240,
    textStyle: { fontFamily: 'system-ui, sans-serif' },
    grid: { left: 8, right: 16, top: 12, bottom: 54, containLabel: true },
    tooltip: {
      trigger: 'item',
      confine: true,
      appendToBody: false,
      backgroundColor: theme.surface,
      borderColor: theme.line,
      textStyle: { color: theme.ink },
      formatter: (params: unknown) => {
        const index = readParamField(params, 'dataIndex')
        if (typeof index !== 'number' || !Number.isInteger(index) || index < 0 || index >= data.length) return ''
        const [hour, day, visits] = data[index]
        return `星期${escapeChartHtml(days[day] ?? '')} ${hour} 时 · ${visits} 次`
      },
    },
    xAxis: {
      type: 'category',
      data: Array.from({ length: 24 }, (_, hour) => String(hour)),
      axisLabel: { color: theme.muted, hideOverlap: true, fontSize: 11 },
      axisLine: { lineStyle: { color: theme.line } },
      axisTick: { show: false },
      splitArea: { show: false },
    },
    yAxis: {
      type: 'category',
      data: [...days],
      inverse: true,
      axisLabel: { color: theme.muted, fontSize: 11 },
      axisLine: { lineStyle: { color: theme.line } },
      axisTick: { show: false },
      splitArea: { show: false },
    },
    visualMap: {
      min: 0,
      max: peak,
      seriesIndex: 0,
      calculable: false,
      orient: 'horizontal',
      left: 'center',
      bottom: 2,
      itemWidth: 10,
      itemHeight: 160,
      padding: 0,
      text: ['多', '少'],
      textGap: 8,
      textStyle: { color: theme.muted },
      inRange: { color: [...theme.sequential] },
    },
    series: [
      {
        name: '访问次数',
        type: 'heatmap',
        data,
        itemStyle: { borderColor: theme.page, borderWidth: 2, borderRadius: 3 },
        emphasis: { itemStyle: { borderColor: theme.ink, borderWidth: 2 } },
      },
    ],
  }
}

/** 日历热力图的固定几何：色块 24px、节距 28px，按钮覆盖层与 ECharts 色块使用同一坐标。 */
export const CALENDAR_CELL = 28
export const CALENDAR_LEFT = 72
export const CALENDAR_TOP = 54
const CALENDAR_RIGHT = 16
const CALENDAR_BOTTOM = 10

export function calendarGeometry(count: number, year: number) {
  const offset = (new Date(Date.UTC(year, 0, 1)).getUTCDay() + 6) % 7
  const weeks = Math.max(1, Math.floor((count + offset + 6) / 7))
  return {
    offset,
    weeks,
    width: CALENDAR_LEFT + weeks * CALENDAR_CELL + CALENDAR_RIGHT,
    height: CALENDAR_TOP + 7 * CALENDAR_CELL + CALENDAR_BOTTOM,
  }
}

export interface CalendarHeatInput {
  cells: { date: string; visits: number }[]
  year: number
  theme: ChartTheme
}

/** 日历热力图：按年份日历坐标渲染每日访问，颜色使用平方根缩放避免高值压住其余日期。 */
export function calendarHeatOption(input: CalendarHeatInput): ChartOption {
  const { cells, year, theme } = input
  const peak = Math.max(1, ...cells.map(cell => cell.visits))
  const scale = Math.max(1, Math.sqrt(peak))
  const data: [string, number][] = cells.map(cell => [cell.date, Math.sqrt(cell.visits)])
  return {
    animation: theme.animation,
    animationDuration: 360,
    animationDurationUpdate: 260,
    textStyle: { fontFamily: 'system-ui, sans-serif' },
    tooltip: {
      trigger: 'item',
      confine: true,
      appendToBody: false,
      backgroundColor: theme.surface,
      borderColor: theme.line,
      textStyle: { color: theme.ink },
      formatter: (params: unknown) => {
        const index = readParamField(params, 'dataIndex')
        if (typeof index !== 'number' || !Number.isInteger(index) || index < 0 || index >= cells.length) return ''
        const cell = cells[index]
        return `${escapeChartHtml(cell.date)} · ${cell.visits} 次`
      },
    },
    calendar: {
      orient: 'horizontal',
      range: [cells[0]?.date ?? `${year}-01-01`, cells[cells.length - 1]?.date ?? `${year}-12-31`],
      cellSize: CALENDAR_CELL,
      left: CALENDAR_LEFT,
      top: CALENDAR_TOP,
      splitLine: { show: false },
      itemStyle: { color: 'transparent', borderWidth: 0 },
      dayLabel: {
        firstDay: 1,
        nameMap: ['日', '一', '二', '三', '四', '五', '六'],
        color: theme.muted,
        fontSize: 12,
        margin: 10,
      },
      monthLabel: {
        nameMap: Array.from({ length: 12 }, (_, month) => `${month + 1}月`),
        color: theme.muted,
        fontSize: 12,
        margin: 8,
      },
      yearLabel: { show: false },
    },
    visualMap: {
      show: false,
      min: 0,
      max: scale,
      seriesIndex: 0,
      calculable: false,
      inRange: { color: [...theme.sequential] },
    },
    series: [
      {
        name: '访问次数',
        type: 'heatmap',
        coordinateSystem: 'calendar',
        data,
        itemStyle: { borderColor: theme.page, borderWidth: 2, borderRadius: 4 },
        emphasis: { itemStyle: { borderColor: theme.ink, borderWidth: 2 } },
      },
    ],
  }
}

export interface SiteTrendInput {
  rows: { day: string; visits: number; previous: number }[]
  range: string
  theme: ChartTheme
}

/** 单站近 30 天访问趋势：本期实线、上期虚线，与详情表格保持同一序列。 */
export function siteTrendOption(input: SiteTrendInput): ChartOption {
  const { rows, range, theme } = input
  const currentColor = theme.series[0]
  const previousColor = theme.series[1]
  return {
    animation: theme.animation,
    animationDuration: 360,
    animationDurationUpdate: 260,
    textStyle: { fontFamily: 'system-ui, sans-serif' },
    title: {
      text: '近 30 天访问趋势',
      subtext: `${range} · 北京时间`,
      left: 12,
      top: 8,
      itemGap: 4,
      textStyle: { color: theme.ink, fontSize: 14, fontWeight: 'bold' },
      subtextStyle: { color: theme.muted, fontSize: 12 },
    },
    legend: { top: 10, right: 12, itemWidth: 16, itemHeight: 8, textStyle: { color: theme.muted }, data: ['本期', '上期'] },
    grid: { left: 12, right: 16, top: 64, bottom: 8, containLabel: true },
    tooltip: {
      trigger: 'axis',
      confine: true,
      appendToBody: false,
      backgroundColor: theme.surface,
      borderColor: theme.line,
      textStyle: { color: theme.ink },
      axisPointer: { type: 'line', lineStyle: { color: theme.muted } },
    },
    xAxis: {
      type: 'category',
      boundaryGap: false,
      data: rows.map(row => row.day),
      axisLabel: { color: theme.muted, hideOverlap: true },
      axisLine: { lineStyle: { color: theme.line } },
      axisTick: { show: false },
    },
    yAxis: {
      type: 'value',
      min: 0,
      minInterval: 1,
      splitNumber: 4,
      axisLabel: { color: theme.muted },
      splitLine: { lineStyle: { color: theme.line } },
    },
    series: [
      {
        name: '本期',
        type: 'line',
        data: rows.map(row => row.visits),
        showSymbol: false,
        lineStyle: { width: 2, color: currentColor, cap: 'round', join: 'round' },
        itemStyle: { color: currentColor },
        emphasis: { focus: 'series' },
      },
      {
        name: '上期',
        type: 'line',
        data: rows.map(row => row.previous),
        showSymbol: false,
        lineStyle: { width: 2, type: 'dashed', color: previousColor, cap: 'round', join: 'round' },
        itemStyle: { color: previousColor },
        emphasis: { focus: 'series' },
      },
    ],
  }
}

export interface SiteHoursInput {
  hours: number[]
  theme: ChartTheme
}

/** 单站近 30 天 24 小时时段分布：单系列柱状，柱顶圆角。 */
export function siteHoursOption(input: SiteHoursInput): ChartOption {
  const { hours, theme } = input
  return {
    animation: theme.animation,
    animationDuration: 360,
    animationDurationUpdate: 260,
    textStyle: { fontFamily: 'system-ui, sans-serif' },
    grid: { left: 8, right: 12, top: 16, bottom: 8, containLabel: true },
    tooltip: {
      trigger: 'axis',
      confine: true,
      appendToBody: false,
      backgroundColor: theme.surface,
      borderColor: theme.line,
      textStyle: { color: theme.ink },
      axisPointer: { type: 'shadow' },
      formatter: (params: unknown) => {
        const list: unknown = Array.isArray(params) ? params[0] : params
        const index = readParamField(list, 'dataIndex')
        if (typeof index !== 'number' || !Number.isInteger(index) || index < 0 || index >= hours.length) return ''
        return `${index} 时 · ${hours[index]} 次`
      },
    },
    xAxis: {
      type: 'category',
      data: Array.from({ length: 24 }, (_, hour) => `${hour}`),
      axisLabel: { color: theme.muted, hideOverlap: true, fontSize: 11 },
      axisLine: { lineStyle: { color: theme.line } },
      axisTick: { show: false },
    },
    yAxis: {
      type: 'value',
      min: 0,
      minInterval: 1,
      splitNumber: 4,
      axisLabel: { color: theme.muted },
      splitLine: { lineStyle: { color: theme.line } },
    },
    series: [
      {
        name: '访问次数',
        type: 'bar',
        data: hours,
        barMaxWidth: 16,
        itemStyle: { color: theme.series[0], borderRadius: [4, 4, 0, 0] },
        emphasis: { focus: 'series' },
      },
    ],
  }
}
