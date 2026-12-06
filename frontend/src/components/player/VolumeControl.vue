<template>
  <div
    v-if="!compact"
    class="flex min-w-0 items-center gap-2"
    @wheel.prevent="onWheel"
  >
    <UiIconButton
      :icon="icon"
      :label="player.isMuted.value ? t('player.unmute') : t('player.mute')"
      size="sm"
      @click="player.toggleMute()"
    />
    <SliderBar
      :model-value="displayPct"
      :label="t('player.volume')"
      :value-text="`${Math.round(displayPct)}%`"
      :step="1"
      :hit-height="28"
      :class="width"
      :track-class="trackClass"
      :fill-class="fillClass"
      :thumb-class="thumbClass"
      @update:model-value="onInput"
      @commit="onCommit"
    />
    <span
      class="tabular w-8 shrink-0 text-right text-[11px] font-medium opacity-70"
      aria-hidden="true"
    >
      {{ Math.round(displayPct) }}%
    </span>
  </div>

  <!-- Compact button (phones & narrow desktop bars): opens a high-precision
       popover slider with -1% / +1% fine nudge controls and live % readout. -->
  <span v-else ref="trigger" class="inline-flex" @wheel.prevent="onWheel">
    <button
      v-if="dark"
      type="button"
      class="press flex h-10 items-center gap-1.5 rounded-full px-2.5 text-xs font-semibold transition-colors duration-(--dur-fast) ease-out-soft hover:bg-white/10"
      :class="open ? 'bg-white/15 text-white' : 'text-white/80'"
      :aria-label="t('player.volume')"
      aria-haspopup="dialog"
      :aria-expanded="open"
      @click="toggle"
    >
      <AppIcon :name="icon" :size="20" />
      <span class="tabular">{{ Math.round(displayPct) }}%</span>
    </button>
    <UiIconButton
      v-else
      :icon="icon"
      :label="t('player.volume')"
      :active="open"
      toggle
      size="sm"
      aria-haspopup="dialog"
      :aria-expanded="open"
      @click="toggle"
    />
    <Teleport to="body">
      <Transition name="menu">
        <div
          v-if="open"
          ref="panel"
          role="dialog"
          :aria-label="t('player.volume')"
          class="fixed z-[70] flex items-center gap-1.5 rounded-[14px] border border-line-3 bg-surface py-1.5 pr-3 pl-1.5 text-fg shadow-float"
          :style="position"
          @keydown.esc.stop="close(true)"
          @wheel.prevent="onWheel"
        >
          <UiIconButton
            :icon="icon"
            :label="
              player.isMuted.value ? t('player.unmute') : t('player.mute')
            "
            size="sm"
            @click="player.toggleMute()"
          />
          <UiIconButton
            icon="minus"
            :label="`${t('player.volume')} -1%`"
            size="sm"
            @click="nudge(-1)"
          />
          <SliderBar
            :model-value="displayPct"
            :label="t('player.volume')"
            :value-text="`${Math.round(displayPct)}%`"
            :step="1"
            :hit-height="32"
            class="w-40 sm:w-44"
            track-class="bg-raised"
            fill-class="bg-accent"
            thumb-class="bg-fg"
            always-thumb
            @update:model-value="onInput"
            @commit="onCommit"
          />
          <UiIconButton
            icon="plus"
            :label="`${t('player.volume')} +1%`"
            size="sm"
            @click="nudge(1)"
          />
          <span
            class="tabular w-9 shrink-0 text-right text-xs font-semibold text-muted"
            aria-hidden="true"
          >
            {{ Math.round(displayPct) }}%
          </span>
        </div>
      </Transition>
    </Teleport>
  </span>
</template>

<script setup>
import { computed, nextTick, onBeforeUnmount, ref, watch } from 'vue'
import AppIcon from '../ui/AppIcon.vue'
import SliderBar from './SliderBar.vue'
import UiIconButton from '../ui/UiIconButton.vue'
import { usePlayer } from '/src/model/player'
import { popoverOrigin } from '/src/lib/motion'
import { useI18n } from '/src/i18n'

const props = defineProps({
  width: { type: String, default: 'w-28' },
  trackClass: { type: String, default: 'bg-raised' },
  fillClass: { type: String, default: 'bg-fg-3 group-hover:bg-accent' },
  thumbClass: { type: String, default: 'bg-fg' },
  // Only a button; the slider opens in a popover.
  compact: { type: Boolean, default: false },
  // Dark-surface trigger styling (for Now playing).
  dark: { type: Boolean, default: false },
})

const player = usePlayer()
const { t } = useI18n()

const displayPct = computed(() =>
  player.isMuted.value ? 0 : player.volume.value * 100
)

const icon = computed(() => {
  if (player.isMuted.value || player.volume.value === 0) return 'volume-mute'
  return player.volume.value < 0.5 ? 'volume-low' : 'volume'
})

function onInput(pct) {
  player.setVolume(pct / 100)
}

function onCommit(pct) {
  player.setVolume(pct / 100, { immediate: true })
}

function nudge(deltaPct) {
  const base = player.isMuted.value ? 0 : Math.round(player.volume.value * 100)
  const next = Math.max(0, Math.min(100, base + deltaPct))
  player.setVolume(next / 100, { immediate: true })
}

function onWheel(event) {
  const step = event.shiftKey ? 1 : 2
  nudge(event.deltaY < 0 ? step : -step)
}

const open = ref(false)
const trigger = ref(null)
const panel = ref(null)
const position = ref({})

function place() {
  const button = trigger.value?.getBoundingClientRect()
  const box = panel.value
  if (!button || !box) return
  const { innerWidth: vw } = window
  const w = box.offsetWidth
  const h = box.offsetHeight
  // The player sits at the bottom of the page: open upwards.
  const top = Math.max(8, button.top - h - 8)
  const left = Math.min(
    Math.max(8, button.left + button.width / 2 - w / 2),
    vw - w - 8
  )
  position.value = {
    left: `${left}px`,
    top: `${top}px`,
    transformOrigin: popoverOrigin({ left, top, width: w, height: h }, button),
  }
}

async function show() {
  position.value = { left: '-9999px', top: '0px' }
  open.value = true
  await nextTick()
  place()
  panel.value?.querySelector('[role="slider"]')?.focus()
  document.addEventListener('pointerdown', onOutside, true)
  window.addEventListener('resize', close)
}

function close(refocus = false) {
  if (!open.value) return
  open.value = false
  document.removeEventListener('pointerdown', onOutside, true)
  window.removeEventListener('resize', close)
  if (refocus === true) trigger.value?.querySelector('button')?.focus()
}

function toggle() {
  if (open.value) close()
  else show()
}

function onOutside(event) {
  if (panel.value?.contains(event.target)) return
  if (trigger.value?.contains(event.target)) return
  close()
}

// The bar grew back: the inline slider takes over.
watch(
  () => props.compact,
  (compact) => {
    if (!compact) close()
  }
)

onBeforeUnmount(() => close())
</script>
