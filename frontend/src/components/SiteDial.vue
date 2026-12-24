<script setup lang="ts">
import { computed, onBeforeUnmount, ref, watch } from 'vue'
import { ChevronLeft, ChevronRight } from 'lucide-vue-next'
import type { Site } from '../api/catalog'
import SiteCover from './SiteCover.vue'

const props = defineProps<{ rows: Site[]; index: number; covers: boolean }>()
const emit = defineEmits<{ select: [index: number] }>()
const knob = ref<HTMLElement>()
const ticks = 24
const angleStep = 360 / ticks
const neighbors = computed(() => [-1, 1].flatMap(offset => {
  const site = props.rows[props.index + offset]
  return site ? [{ site, offset }] : []
}))
let drag: { id:number; angle:number; turns:number; start:number; cx:number; cy:number } | undefined

function select(index: number) {
  const next = Math.max(0, Math.min(props.rows.length - 1, Math.round(index)))
  if (next !== props.index) emit('select', next)
}
function selectFromRange(event: Event) {
  const input = event.currentTarget
  if (input instanceof HTMLInputElement && Number.isFinite(input.valueAsNumber)) {
    select(input.valueAsNumber)
  }
}
function keydown(event: KeyboardEvent) {
  if (event.isComposing || event.altKey || event.ctrlKey || event.metaKey) return
  const keys = new Map([
    ['ArrowLeft', -1], ['ArrowDown', -1], ['ArrowRight', 1], ['ArrowUp', 1],
    ['PageDown', -10], ['PageUp', 10], ['Home', -props.index], ['End', props.rows.length],
  ])
  const delta = keys.get(event.key)
  if (delta === undefined) return
  event.preventDefault()
  event.stopPropagation()
  release()
  select(props.index + delta)
}
function begin(event: PointerEvent) {
  const element = knob.value
  if (!element || drag || event.button !== 0 || !event.isPrimary) return
  const rect = element.getBoundingClientRect()
  const cx = rect.left + rect.width / 2, cy = rect.top + rect.height / 2
  if (Math.hypot(event.clientX - cx, event.clientY - cy) < 10) return
  element.setPointerCapture(event.pointerId)
  drag = { id:event.pointerId, angle:Math.atan2(event.clientY - cy, event.clientX - cx), turns:0, start:props.index, cx, cy }
}
function turn(event: PointerEvent) {
  if (!drag || drag.id !== event.pointerId) return
  const x = event.clientX - drag.cx, y = event.clientY - drag.cy
  if (Math.hypot(x, y) < 10) return
  const angle = Math.atan2(y, x)
  // 跨越正负 π 时取最短角差，到达首尾后立即允许反向旋转。
  const delta = angle - drag.angle
  drag.angle = angle
  const steps = Math.atan2(Math.sin(delta), Math.cos(delta)) * ticks / (2 * Math.PI)
  drag.turns = Math.max(-drag.start, Math.min(props.rows.length - 1 - drag.start, drag.turns + steps))
  select(drag.start + drag.turns)
}
function release(event?: PointerEvent) {
  if (!drag || (event && event.pointerId !== drag.id)) return
  const { id } = drag
  drag = undefined
  if (knob.value?.hasPointerCapture(id)) knob.value.releasePointerCapture(id)
}
watch(() => props.rows, () => release())
onBeforeUnmount(() => release())
</script>

<template>
  <section class="dial" aria-label="网站调频">
    <div class="controls">
      <button type="button" aria-label="上一个网站" :disabled="index === 0" @click="select(index - 1)"><ChevronLeft /></button>
      <div ref="knob" class="knob" tabindex="0" role="slider" aria-label="旋转选择网站"
        :aria-valuemin="1" :aria-valuemax="rows.length" :aria-valuenow="index + 1" :aria-valuetext="`${index + 1} · ${rows[index]?.name}`"
        @keydown="keydown" @pointerdown="begin" @pointermove="turn" @pointerup="release" @pointercancel="release" @lostpointercapture="release">
        <span class="face" :style="{ transform: `rotate(${index * angleStep}deg)` }" />
        <strong>{{ index + 1 }}</strong>
      </div>
      <button type="button" aria-label="下一个网站" :disabled="index + 1 >= rows.length" @click="select(index + 1)"><ChevronRight /></button>
    </div>
    <div class="tuner">
      <small>第 {{ index + 1 }} / {{ rows.length }} 站</small>
      <strong aria-live="polite" aria-atomic="true">{{ rows[index]?.name }}</strong>
      <input type="range" aria-label="快速定位网站" min="0" :max="rows.length - 1" :value="index" @input="selectFromRange">
      <small>旋转或按方向键选站，点击当前卡片访问。</small>
    </div>
    <div class="previews" v-if="neighbors.length">
      <button v-for="{site,offset} in neighbors" :key="site.id" :class="{ previous: offset < 0 }" type="button" @click="select(index + offset)">
        <SiteCover v-if="covers" :site="site" />
        <span>{{ offset < 0 ? '上一站' : '下一站' }} · {{ site.name }}</span>
      </button>
    </div>
  </section>
</template>

<style scoped>
.dial { display:flex; align-items:center; flex-wrap:wrap; gap:var(--gap); padding:var(--gap); background:var(--panel); border:1px solid var(--line); border-radius:var(--radius); margin-bottom:var(--gap) }
.controls { display:flex; align-items:center; justify-content:center; gap:8px; margin-inline:auto }
.knob { position:relative; display:grid; place-items:center; width:112px; aspect-ratio:1; border-radius:50%; background:repeating-conic-gradient(var(--muted) 0deg 1deg,transparent 1deg 15deg); cursor:grab; touch-action:none; user-select:none }
.knob:active { cursor:grabbing }
.face { position:absolute; inset:9px; border-radius:inherit; background:linear-gradient(145deg,var(--panel),var(--paper)); border:1px solid var(--line); box-shadow:inset 0 0 0 4px var(--panel),0 5px 0 var(--line) }
.face::after { content:''; display:block; width:4px; height:16px; background:var(--accent); margin:6px auto; border-radius:4px }
.knob strong { position:relative; font-size:1.15rem; font-variant-numeric:tabular-nums }
.tuner { flex:1 1 210px; min-width:0; display:grid; gap:6px; overflow-wrap:anywhere }
.tuner input { width:100%; margin:0; accent-color:var(--accent); min-height:32px }
.previews { flex:1 1 280px; min-width:0; display:grid; grid-template-columns:repeat(2,minmax(0,1fr)); gap:8px; perspective:700px }
.previews button { display:grid; gap:5px; min-width:0; height:auto; padding:8px; border:1px solid var(--line); background:var(--paper); border-radius:var(--radius) }
.previews span { overflow:hidden; text-overflow:ellipsis; white-space:nowrap }
@media(prefers-reduced-motion:no-preference) {
  :root[data-motion='3'] .previews button { transform:rotateY(-16deg) }
  :root[data-motion='3'] .previews .previous { transform:rotateY(16deg) }
  :root:is([data-motion='2'],[data-motion='3']) .knob:not(:active) .face { transition:transform var(--search-duration) ease-out }
}
</style>
