<script setup lang="ts">
import { computed, useId } from 'vue'

import { automaticCover, paletteFor, parseCover, type Cover } from '../utils/cover'

const props = defineProps<{ name: string; category: string; saved?: string | null; draft?: Cover; iconHue?: number }>()
const uid = useId()
const design = computed(() => {
  const explicit = props.draft ?? parseCover(props.saved)
  const { template, seed, hue, initial, palette } = explicit ?? automaticCover(props.name, props.category, 0, props.iconHue)
  return {
    template,
    shift: (seed >>> 12) % 64,
    ...(palette ?? paletteFor(hue)),
    initial,
  }
})
</script>

<template>
  <svg viewBox="0 0 420 156" class="art-cover" aria-hidden="true" focusable="false" :style="{color:design.ink}">
    <defs>
      <linearGradient :id="uid" x1="0" x2="1" y1="0" y2="1">
        <stop :stop-color="design.tone"/><stop offset="1" :stop-color="design.light"/>
      </linearGradient>
      <linearGradient v-if="design.template === 'metal'" :id="`${uid}-chrome`" x1="0" y1="0" x2="0.25" y2="1">
        <stop :stop-color="design.light"/><stop offset=".23" :stop-color="design.tone"/>
        <stop offset=".47" :stop-color="design.ink"/><stop offset=".51" :stop-color="design.light"/>
        <stop offset=".75" :stop-color="design.tone"/><stop offset="1" :stop-color="design.ink"/>
      </linearGradient>
      <radialGradient v-if="design.template === 'liquid'" :id="`${uid}-pool`" cx=".35" cy=".25" r=".8">
        <stop :stop-color="design.light"/><stop offset=".48" :stop-color="design.accent"/>
        <stop offset="1" :stop-color="design.tone"/>
      </radialGradient>
      <pattern v-if="design.template === 'grid'" :id="`${uid}-mesh`" patternUnits="userSpaceOnUse" width="24" height="24">
        <path d="M0 24V0H24" fill="none" :stroke="design.light" stroke-opacity=".4"/>
      </pattern>
      <pattern v-if="design.template === 'grain'" :id="`${uid}-grain`" patternUnits="userSpaceOnUse" width="23" height="19">
        <path d="M1 2h1m6 3h2m7 1h1M4 10h1m9 3h1m5 2h1M8 17h1M20 1h1" :stroke="design.light" stroke-width="1.5"/>
        <path d="M3 6h1m8 2h1m7 1h1M5 15h2m5 2h1M11 1h1" stroke="currentColor"/>
      </pattern>
    </defs>
    <rect width="420" height="156" :fill="`url(#${uid})`" />
    <g v-if="design.template === 'arch'" :transform="`translate(${design.shift} 0)`">
      <circle cx="260" cy="80" r="110" fill="currentColor"/>
      <circle cx="260" cy="80" r="66" :fill="design.accent"/>
      <path d="M194 156V80a66 66 0 0 1 132 0v76" :fill="`url(#${uid})`"/>
      <path d="M226 156V80a34 34 0 0 1 68 0v76" fill="currentColor"/>
    </g>
    <g v-else-if="design.template === 'landscape'">
      <circle :cx="270 + design.shift" cy="51" r="35" :fill="design.accent"/>
      <path d="M0 136Q90 24 192 96T420 45V156H0Z" :fill="design.tone"/>
      <path d="M0 104Q125 181 256 98T420 120V156H0Z" fill="currentColor"/>
      <path d="M0 124Q125 201 256 118T420 140" fill="none" :stroke="design.light"/>
    </g>
    <g v-else-if="design.template === 'geometry'" :transform="`translate(${design.shift} 0) rotate(-24 210 78)`">
      <rect v-for="n in 6" :key="n" :x="n*48+12" :y="n*12-100" width="38" height="270" rx="19"
        :fill="n===4 ? design.accent : design.ink"/>
    </g>
    <g v-else-if="design.template === 'swiss'">
      <rect width="420" height="156" :fill="design.light"/>
      <rect width="132" height="156" fill="currentColor"/>
      <circle :cx="212+design.shift" cy="78" r="68" :fill="design.tone"/>
      <path d="M346 22v112m-20-56h70" stroke="currentColor" stroke-width="12"/>
      <text x="12" y="116" font-size="94" font-weight="900" :fill="design.light">{{ design.initial }}</text>
    </g>
    <g v-else-if="design.template === 'liquid'">
      <path d="M-20 12Q72 158 146 52T290 71T458-10V180H-20Z" :fill="`url(#${uid}-pool)`"/>
      <ellipse :cx="74+design.shift" cy="120" rx="110" ry="60" :fill="`url(#${uid}-pool)`" transform="rotate(-28 125 120)"/>
    </g>
    <g v-else-if="design.template === 'metal'" :transform="`translate(${design.shift-32} 0)`">
      <path d="M80 100C80-32 290 202 324 63S55 40 80 100Z" fill="none" :stroke="`url(#${uid}-chrome)`" stroke-width="52"/>
    </g>
    <g v-else-if="design.template === 'glass'">
      <circle :cx="130+design.shift" cy="70" r="78" fill="currentColor"/>
      <circle cx="290" cy="110" r="52" :fill="design.accent"/>
      <rect v-for="n in 4" :key="n" :x="n*52" :y="n*9-6" width="156" height="99" rx="18" :fill="design.light" fill-opacity=".22" :stroke="design.light"/>
    </g>
    <g v-else-if="design.template === 'cube'" :transform="`translate(${design.shift-32} 0)`">
      <g v-for="n in 3" :key="n" :transform="`translate(${n*96-18} ${n%2 ? 76 : 32})`">
        <path d="M-48 0 0-26 48 0 0 26Z" :fill="design.light"/>
        <path d="M-48 0 0 26V100L-48 74Z" fill="currentColor"/>
        <path d="M48 0 0 26V100L48 74Z" :fill="n===2 ? design.accent : design.tone"/>
      </g>
    </g>
    <g v-else-if="design.template === 'grain'">
      <circle :cx="120+design.shift" cy="76" r="92" :fill="design.accent"/>
      <path d="M0 100 420 46V156H0Z" fill="currentColor"/>
      <rect width="420" height="156" :fill="`url(#${uid}-grain)`" opacity=".42"/>
    </g>
    <g v-else-if="design.template === 'abstract'" fill="none" stroke-width="32">
      <path d="M-40 30Q156 190 205 64T455 122" stroke="currentColor"/>
      <path d="M20 186Q146-62 206 84T388-52" :stroke="design.accent"/>
      <circle :cx="80+design.shift" cy="67" r="32" :stroke="design.light"/>
    </g>
    <g v-else-if="design.template === 'grid'">
      <rect width="420" height="156" fill="currentColor"/>
      <rect width="420" height="156" :fill="`url(#${uid}-mesh)`"/>
      <g :transform="`translate(${192+design.shift} 72)`" :stroke="design.accent" fill="none">
        <circle r="56"/><circle r="42" stroke-dasharray="3 5" stroke-width="6"/>
        <path d="M-130 0H130M0-70V70M-20-20H20V20H-20Z"/>
      </g>
    </g>
    <g v-else>
      <rect width="420" height="156" fill="currentColor"/>
      <circle :cx="265+design.shift" cy="78" r="111" :fill="`url(#${uid})`"/>
      <text x="48" y="132" font-size="146" font-weight="900" :fill="design.light">{{ design.initial }}</text>
      <path d="M222 78H390m-40-40 40 40-40 40" fill="none" stroke="currentColor" stroke-width="8"/>
    </g>
  </svg>
</template>

<style scoped>
.art-cover { display:block; width:100%; height:auto; border-radius:var(--radius); overflow:hidden; pointer-events:none; }
</style>
