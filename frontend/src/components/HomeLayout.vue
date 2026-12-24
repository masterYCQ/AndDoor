<script setup lang="ts">
import { ref } from 'vue'
import { ArrowDown, ArrowUp, GripVertical } from 'lucide-vue-next'
import { labels, useHome, type ModuleId } from '../stores/home'

const home = useHome()
const modal = ref<HTMLDialogElement>()
const source = ref<ModuleId>()
const reset = ref(false)
const announcement = ref('')
function move(key: ModuleId, index: number) {
  home.move(key, index)
  announcement.value = `${labels[key]}已移到第 ${index + 1} 位`
  source.value = undefined
}
</script>

<template>
  <button @click="modal?.showModal()">首页布局</button>
  <dialog ref="modal" aria-label="首页布局" @close="reset=false; source=undefined; announcement=''">
    <div class="row"><h2>首页布局</h2><button autofocus @click="modal?.close()">完成</button></div>
    <p>拖动或使用箭头排序。勾选要显示的模块，仅影响当前浏览器。</p>
    <ol>
      <li v-for="(id, i) in home.order" :key="id" draggable="true" @dragstart="source=id"
        @dragover.prevent @drop.prevent="source && move(source,i)" @dragend="source=undefined">
        <GripVertical aria-hidden="true" />
        <label><input type="checkbox" :checked="!home.hidden.includes(id)" @change="home.toggle(id)">{{ labels[id] }}</label>
        <button :aria-label="`上移${labels[id]}`" :disabled="i===0" @click="move(id,i-1)"><ArrowUp /></button>
        <button :aria-label="`下移${labels[id]}`" :disabled="i===home.order.length-1" @click="move(id,i+1)"><ArrowDown /></button>
      </li>
    </ol>
    <p aria-live="polite">{{ announcement }}</p>
    <p v-if="home.notice" role="alert">{{ home.notice }}</p>
    <button v-if="!reset" @click="reset=true">恢复默认布局</button>
    <div v-else class="row"><button @click="reset=false">取消</button><button class="primary" @click="home.reset();reset=false;announcement='已恢复默认布局'">确认恢复全部模块</button></div>
  </dialog>
</template>

<style scoped>
ol { padding:0; }
li,label { display:flex; align-items:center; gap:6px; }
li { border-bottom:1px solid var(--line); cursor:grab; padding-block:6px; }
label { flex:1; min-height:44px; }
input { width:18px; height:18px; accent-color:var(--accent); }
li button { padding:8px; }
</style>
