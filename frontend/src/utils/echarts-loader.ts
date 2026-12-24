/**
 * ECharts 运行时的懒加载入口。组件只引用本文件的加载函数，真正的图表库在动态导入成功后才下载。
 * 首次加载失败后会清除缓存以便重试；加载成功时通知等待中的图表容器重新创建实例。
 */

import type { EChartsType } from 'echarts/core'

export type { EChartsType }

export interface ChartRuntime {
  createChart(host: HTMLElement): EChartsType
}

let pending: Promise<ChartRuntime> | null = null
const listeners = new Set<() => void>()

/** 动态加载 ECharts 运行时；加载失败时清除缓存，允许组件重试。 */
export function loadChartRuntime(): Promise<ChartRuntime> {
  if (!pending) {
    pending = import('./echarts-runtime')
      .then(module => {
        const runtime: ChartRuntime = { createChart: module.createChart }
        for (const listener of [...listeners]) listener()
        return runtime
      })
      .catch((error: unknown) => {
        pending = null
        throw error
      })
  }
  return pending
}

/** 订阅图表运行时首次加载成功，用于让因同一次失败而退化的图表自动恢复；返回取消订阅函数。 */
export function onChartRuntimeReady(listener: () => void): () => void {
  listeners.add(listener)
  return () => {
    listeners.delete(listener)
  }
}
