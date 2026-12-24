/**
 * 按需加载的 ECharts 运行时：只注册统计中心使用的折线、柱状与热力图及必要组件。
 * 仅在动态导入本模块时执行注册，首页与目录不加载 ECharts；无障碍名称由调用方的原生 SVG、表格与按钮提供。
 */

import { BarChart, HeatmapChart, LineChart } from 'echarts/charts'
import {
  CalendarComponent,
  GridComponent,
  LegendComponent,
  TitleComponent,
  TooltipComponent,
  VisualMapComponent,
} from 'echarts/components'
import { init, use, type EChartsType } from 'echarts/core'
import { CanvasRenderer } from 'echarts/renderers'

// 统计中心实际用到的图表与组件集中注册，避免引入完整 ECharts 包。
use([
  LineChart,
  BarChart,
  HeatmapChart,
  GridComponent,
  TitleComponent,
  TooltipComponent,
  LegendComponent,
  VisualMapComponent,
  CalendarComponent,
  CanvasRenderer,
])

/** 在宿主元素上创建 Canvas 渲染的图表实例。 */
export function createChart(host: HTMLElement): EChartsType {
  return init(host, undefined, { renderer: 'canvas' })
}
