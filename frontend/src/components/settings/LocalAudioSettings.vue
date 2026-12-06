<template>
  <SettingGroup
    :title="t('localAudio.title')"
    :description="t('localAudio.hint')"
  >
    <SettingRow
      v-if="player.localAudioAvailable.value"
      :label="t('localAudio.activeOutput')"
      :description="t('localAudio.activeOutputHint')"
    >
      <UiSegmented
        :model-value="player.outputTarget.value"
        show-labels
        :options="[
          {
            value: 'browser',
            icon: 'monitor',
            label: t('player.outputBrowser'),
          },
          {
            value: 'local',
            icon: 'speaker',
            label: t('player.outputServerShort'),
          },
        ]"
        @update:model-value="switchOutput"
      />
    </SettingRow>

    <template v-if="auth.isAdmin.value">
      <SettingRow
        :label="t('localAudio.enable')"
        :description="t('localAudio.enableHint')"
      >
        <UiSwitch
          v-model="localAudio.enabled"
          :aria-label="t('localAudio.enable')"
        />
      </SettingRow>

      <SettingRow
        v-if="localAudio.enabled"
        :label="t('localAudio.defaultOutput')"
        :description="t('localAudio.defaultOutputHint')"
      >
        <UiSwitch
          v-model="localAudio.default_output"
          :aria-label="t('localAudio.defaultOutput')"
        />
      </SettingRow>

      <SettingRow
        v-if="localAudio.enabled"
        :label="t('localAudio.backend')"
        :description="t('localAudio.backendHint')"
      >
        <UiSelect
          v-model="localAudio.backend"
          :options="backendOptions"
          :label="t('localAudio.backend')"
          icon="speaker"
        />
      </SettingRow>

      <SettingRow
        v-if="localAudio.enabled"
        :label="t('localAudio.device')"
        :description="t('localAudio.deviceHint')"
        stacked
      >
        <div class="flex flex-col gap-2 sm:flex-row">
          <UiSelect
            :model-value="selectedKnownDevice"
            :options="deviceOptions"
            :label="t('localAudio.device')"
            class="min-w-0 flex-1"
            @update:model-value="pickDevice"
          />
          <UiInput
            v-model="localAudio.device"
            :placeholder="'default'"
            :aria-label="t('localAudio.deviceCustom')"
            class="sm:w-48"
          />
        </div>
      </SettingRow>

      <div class="border-t border-line px-5 pt-4 pb-1">
        <p class="text-sm font-semibold text-fg">
          {{ t('localAudio.haTitle') }}
        </p>
        <p class="mt-0.5 text-xs text-muted">
          {{ t('localAudio.haHint') }}
        </p>
      </div>

      <SettingRow
        :label="t('localAudio.haUrl')"
        :description="t('localAudio.haUrlHint')"
        stacked
      >
        <UiInput
          v-model="localAudio.ha_url"
          placeholder="http://homeassistant.local:8123"
          :aria-label="t('localAudio.haUrl')"
          mono
        />
      </SettingRow>

      <SettingRow
        :label="t('localAudio.haToken')"
        :description="t('localAudio.haTokenHint')"
        stacked
      >
        <UiInput
          v-model="localAudio.ha_token"
          type="password"
          autocomplete="off"
          placeholder="eyJhbGciOi..."
          :aria-label="t('localAudio.haToken')"
          mono
        />
      </SettingRow>

      <SettingRow
        :label="t('localAudio.haEntityId')"
        :description="t('localAudio.haEntityIdHint')"
        stacked
      >
        <UiInput
          v-model="localAudio.ha_entity_id"
          placeholder="switch.speakers"
          :aria-label="t('localAudio.haEntityId')"
          mono
        />
      </SettingRow>

      <SettingRow
        :label="t('localAudio.haAutoPowerOn')"
        :description="t('localAudio.haAutoPowerOnHint')"
      >
        <UiSwitch
          v-model="localAudio.ha_auto_power_on"
          :aria-label="t('localAudio.haAutoPowerOn')"
        />
      </SettingRow>

      <div class="flex flex-col gap-2 px-5 py-3">
        <div class="flex flex-wrap items-center gap-2">
          <UiButton
            variant="ghost"
            size="sm"
            :loading="haTesting"
            :disabled="!haFieldsFilled"
            @click="testHaConnection"
          >
            {{ t('localAudio.haTest') }}
          </UiButton>
          <UiButton
            v-if="player.speakerConfigured.value"
            variant="ghost"
            size="sm"
            :loading="player.speakerBusy.value"
            @click="toggleSpeaker"
          >
            {{
              player.speakerState.value === 'on'
                ? t('player.speakerPowerOff')
                : t('player.speakerPowerOn')
            }}
          </UiButton>
          <span
            v-if="haStatus"
            class="text-xs font-medium text-accent"
            role="status"
          >
            {{ haStatus }}
          </span>
        </div>
        <p v-if="haError" class="text-sm text-danger" role="alert">
          {{ haError }}
        </p>
      </div>
    </template>

    <div
      class="flex flex-col gap-3 border-t border-line px-5 py-4"
      role="status"
    >
      <div class="flex flex-wrap items-center justify-between gap-2">
        <p class="text-sm text-muted">
          <span
            class="font-medium"
            :class="caps.available ? 'text-fg' : 'text-muted'"
          >
            {{
              caps.available
                ? t('localAudio.statusReady', {
                    backend: caps.resolved_backend || caps.backend || 'alsa',
                    device: localAudio.device || 'default',
                  })
                : t('localAudio.statusUnavailable')
            }}
          </span>
          <span v-if="installedSummary" class="ml-1.5 text-xs text-muted">
            ({{ installedSummary }})
          </span>
        </p>
        <UiButton
          variant="ghost"
          size="sm"
          :loading="refreshing"
          @click="refreshDevices"
        >
          {{ t('localAudio.refreshDevices') }}
        </UiButton>
      </div>

      <div
        v-if="caps.available && localAudio.enabled"
        class="flex flex-col gap-2 sm:flex-row sm:items-center"
      >
        <UiInput
          v-model="streamUrl"
          :placeholder="EXAMPLE_STREAM"
          :aria-label="t('localAudio.streamUrlLabel')"
          class="min-w-0 flex-1"
          @keydown.enter.prevent="playDirectStream"
        />
        <div class="flex shrink-0 items-center gap-2">
          <UiButton
            size="sm"
            :loading="testing"
            :disabled="!streamUrl.trim()"
            @click="playDirectStream"
          >
            {{ t('localAudio.playStream') }}
          </UiButton>
          <UiButton
            v-if="player.localAudioActive.value"
            variant="ghost"
            size="sm"
            @click="stopServer"
          >
            {{ t('localAudio.stopServer') }}
          </UiButton>
        </div>
      </div>

      <p v-if="error" class="text-sm text-danger" role="alert">{{ error }}</p>
    </div>
  </SettingGroup>
</template>

<script setup>
import { computed, onMounted, ref } from 'vue'
import SettingGroup from './SettingGroup.vue'
import SettingRow from './SettingRow.vue'
import UiButton from '../ui/UiButton.vue'
import UiInput from '../ui/UiInput.vue'
import UiSegmented from '../ui/UiSegmented.vue'
import UiSelect from '../ui/UiSelect.vue'
import UiSwitch from '../ui/UiSwitch.vue'
import API from '/src/model/api'
import { useAuth } from '/src/model/auth'
import { usePlayer } from '/src/model/player'
import { useSettingsManager } from '/src/model/settings'
import { useI18n } from '/src/i18n'

const EXAMPLE_STREAM = 'http://ice1.somafm.com/groovesalad-128-mp3'

const { t } = useI18n()
const auth = useAuth()
const player = usePlayer()
const sm = useSettingsManager()

const refreshing = ref(false)
const testing = ref(false)
const error = ref('')
const streamUrl = ref(EXAMPLE_STREAM)
const detected = ref(null)
const haTesting = ref(false)
const haStatus = ref('')
const haError = ref('')

const localAudio = computed(() => {
  if (!sm.settings.value.local_audio) {
    sm.settings.value.local_audio = {
      enabled: true,
      default_output: false,
      backend: 'auto',
      device: 'default',
      ha_url: '',
      ha_token: '',
      ha_entity_id: '',
      ha_auto_power_on: false,
    }
  }
  return sm.settings.value.local_audio
})

const haFieldsFilled = computed(() =>
  Boolean(
    String(localAudio.value.ha_url || '').trim() &&
    String(localAudio.value.ha_token || '').trim() &&
    String(localAudio.value.ha_entity_id || '').trim()
  )
)

const caps = computed(() => detected.value || player.localAudioInfo.value)

const installedSummary = computed(() => {
  const map = caps.value?.backends || {}
  const found = Object.entries(map)
    .filter(([, ok]) => ok)
    .map(([name]) => name)
  if (!found.length) return ''
  const parts = [`${t('localAudio.detected')}: ${found.join(', ')}`]
  if (caps.value?.is_linux && caps.value?.has_snd_device === false) {
    parts.push('/dev/snd missing')
  }
  return parts.join(' · ')
})

const backendOptions = computed(() => [
  { value: 'auto', label: t('localAudio.backendAuto') },
  { value: 'mpg123', label: 'mpg123 (-o alsa)' },
  { value: 'aplay', label: 'aplay (ALSA PCM + ffmpeg)' },
  { value: 'mpv', label: 'mpv (--ao=alsa)' },
])

const deviceOptions = computed(() => {
  const raw = Array.isArray(caps.value?.devices) ? caps.value.devices : []
  const list = raw.length
    ? raw.map((d) => ({ value: d.id, label: d.label || d.id }))
    : [{ value: 'default', label: 'default' }]
  const cur = String(localAudio.value.device || 'default')
  if (!list.some((opt) => opt.value === cur)) {
    list.push({ value: cur, label: cur })
  }
  return list
})

const selectedKnownDevice = computed(() =>
  String(localAudio.value.device || 'default')
)

function pickDevice(value) {
  localAudio.value.device = value || 'default'
}

async function switchOutput(target) {
  error.value = ''
  const ok = await player.setOutputTarget(target)
  if (!ok) error.value = t('localAudio.statusUnavailable')
}

async function refreshDevices() {
  refreshing.value = true
  error.value = ''
  try {
    const res = await API.getLocalPlayerDevices()
    detected.value = res.data
    await player.refreshLocalAudio()
  } catch (err) {
    error.value = err?.response?.data?.detail || t('toast.actionFailed')
  } finally {
    refreshing.value = false
  }
}

async function playDirectStream() {
  const url = streamUrl.value.trim()
  if (!url) return
  testing.value = true
  error.value = ''
  try {
    await player.setOutputTarget('local')
    const ok = await player.playStreamUrl(url)
    if (!ok) {
      error.value = player.playError.value || t('toast.actionFailed')
    }
  } catch (err) {
    error.value = err?.response?.data?.detail || t('toast.actionFailed')
  } finally {
    testing.value = false
  }
}

async function stopServer() {
  error.value = ''
  try {
    await API.localPlayerStop()
    await player.refreshLocalAudio({
      apply: player.outputTarget.value === 'local',
    })
  } catch (err) {
    error.value = err?.response?.data?.detail || t('toast.actionFailed')
  }
}

async function testHaConnection() {
  haTesting.value = true
  haStatus.value = ''
  haError.value = ''
  try {
    const res = await API.testSpeakerPower({
      ha_url: localAudio.value.ha_url,
      ha_token: localAudio.value.ha_token,
      ha_entity_id: localAudio.value.ha_entity_id,
    })
    const data = res?.data
    if (data?.ok) {
      haStatus.value = t('localAudio.haConnected', {
        name: data.friendly_name || data.entity_id,
        state: data.state,
      })
    } else {
      haError.value = data?.error || t('toast.actionFailed')
    }
  } catch (err) {
    haError.value = err?.response?.data?.detail || t('toast.actionFailed')
  } finally {
    haTesting.value = false
  }
}

async function toggleSpeaker() {
  haError.value = ''
  const res = await player.toggleSpeakerPower()
  if (res?.error) {
    haError.value = res.error
  } else if (res?.state) {
    haStatus.value = t('localAudio.haConnected', {
      name: res.friendly_name || res.entity_id,
      state: res.state,
    })
  }
}

onMounted(() => {
  void refreshDevices()
})
</script>
