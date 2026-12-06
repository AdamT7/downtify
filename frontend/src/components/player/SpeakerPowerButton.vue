<template>
  <button
    v-if="player.speakerConfigured.value && dark"
    type="button"
    class="press flex size-10 items-center justify-center rounded-full transition-colors duration-(--dur-fast) ease-out-soft hover:bg-white/10 disabled:opacity-50"
    :class="isOn ? 'text-accent' : 'text-white/75'"
    :aria-label="label"
    :aria-pressed="isOn"
    :title="tooltip"
    :disabled="player.speakerBusy.value"
    @click="toggle"
  >
    <AppIcon name="power" :size="20" />
  </button>
  <UiIconButton
    v-else-if="player.speakerConfigured.value"
    icon="power"
    :label="tooltip"
    :active="isOn"
    toggle
    :disabled="player.speakerBusy.value"
    :size="size"
    @click="toggle"
  />
</template>

<script setup>
import { computed } from 'vue'
import AppIcon from '../ui/AppIcon.vue'
import UiIconButton from '../ui/UiIconButton.vue'
import { usePlayer } from '/src/model/player'
import { useUi } from '/src/model/ui'
import { useI18n } from '/src/i18n'

defineProps({
  size: { type: String, default: 'sm' },
  dark: { type: Boolean, default: false },
})

const player = usePlayer()
const ui = useUi()
const { t } = useI18n()

const isOn = computed(() => player.speakerState.value === 'on')

const label = computed(() =>
  isOn.value ? t('player.speakerPowerOff') : t('player.speakerPowerOn')
)

const tooltip = computed(() =>
  player.speakerName.value
    ? `${player.speakerName.value} · ${label.value}`
    : label.value
)

async function toggle() {
  const res = await player.toggleSpeakerPower()
  if (res?.error) {
    ui.toast(res.error, { kind: 'error' })
  }
}
</script>
