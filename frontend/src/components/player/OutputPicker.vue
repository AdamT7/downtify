<template>
  <UiMenu
    v-if="player.localAudioAvailable.value"
    :items="items"
    :label="t('player.audioOutput')"
    :align="align"
    :size="size"
  >
    <template #trigger>
      <button
        v-if="dark"
        type="button"
        class="press flex h-10 items-center gap-2 rounded-full px-3 text-xs font-semibold transition-colors duration-(--dur-fast) ease-out-soft hover:bg-white/10"
        :class="isLocal ? 'text-accent' : 'text-white/75'"
        :aria-label="t('player.audioOutput')"
        :title="tooltip"
      >
        <AppIcon name="speaker" :size="20" />
        <span v-if="isLocal" class="hidden sm:inline">{{
          t('player.outputServerShort')
        }}</span>
      </button>
      <UiIconButton
        v-else
        icon="speaker"
        :label="tooltip"
        :active="isLocal"
        toggle
        :size="size"
      />
    </template>
  </UiMenu>
</template>

<script setup>
import { computed } from 'vue'
import AppIcon from '../ui/AppIcon.vue'
import UiIconButton from '../ui/UiIconButton.vue'
import UiMenu from '../ui/UiMenu.vue'
import { usePlayer } from '/src/model/player'
import { useI18n } from '/src/i18n'

defineProps({
  size: { type: String, default: 'sm' },
  align: { type: String, default: 'end' },
  dark: { type: Boolean, default: false },
})

const player = usePlayer()
const { t } = useI18n()

const isLocal = computed(() => player.outputTarget.value === 'local')

const serverLabel = computed(() => {
  const info = player.localAudioInfo.value
  const details = [info.backend, info.device].filter(Boolean).join(' · ')
  return details
    ? `${t('player.outputServer')} (${details})`
    : t('player.outputServer')
})

const tooltip = computed(() =>
  isLocal.value ? serverLabel.value : t('player.outputBrowser')
)

const items = computed(() => [
  { heading: t('player.audioOutput') },
  {
    label: t('player.outputBrowser'),
    icon: 'monitor',
    checked: !isLocal.value,
    action: () => player.setOutputTarget('browser'),
  },
  {
    label: serverLabel.value,
    icon: 'speaker',
    checked: isLocal.value,
    action: () => player.setOutputTarget('local'),
  },
])
</script>
