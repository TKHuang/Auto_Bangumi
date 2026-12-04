<script lang="ts" setup>
import type { ItemReply } from '@/store/ledger';
import { KNOWN_CODES, resultTone } from '@/utils/ledger';

const props = defineProps<{ reply?: ItemReply }>();

const { t, returnUserLangText } = useMyI18n();

const view = computed(() => {
  const run = props.reply;
  if (!run) return null;
  if (run.phase === 'running') {
    return { tone: 'pending', label: t('ledger.reply.running'), text: '' };
  }
  if (run.phase === 'failed') {
    const said = returnUserLangText({
      en: run.error.msg_en,
      'zh-CN': run.error.msg_zh,
    });
    return {
      tone: 'error',
      label: t('ledger.reply.failed'),
      text:
        run.error.status === 409 && said
          ? said
          : t('ledger.results.unknown_request'),
    };
  }
  const { reply } = run;
  const label = t(`ledger.results.result.${reply.result}`);
  const tone = resultTone(reply.result);
  if (reply.action === 'retry' && reply.code === 'write_unconfirmed') {
    return { tone, label, text: t('ledger.reply.still_unconfirmed') };
  }
  if (reply.action === 'recheck' && reply.result === 'done') {
    return { tone, label, text: t('ledger.reply.rechecked') };
  }
  let text = '';
  if (reply.code) {
    text = KNOWN_CODES.has(reply.code)
      ? t(`ledger.code.${reply.code}`)
      : t('ledger.code.unknown', { code: reply.code });
  } else {
    text = t(`ledger.results.explain.${reply.result}`);
  }
  return { tone, label, text };
});
const detail = computed(() =>
  props.reply?.phase === 'answered' ? props.reply.reply.detail : ''
);
</script>

<template>
  <div v-if="view" class="lg-reply" aria-live="polite" data-testid="item-reply">
    <span class="lg-tone" :class="`lg-tone--${view.tone}`">{{
      view.label
    }}</span>
    <div class="lg-results__text">
      <div v-if="view.text">{{ view.text }}</div>
      <details v-if="detail" class="lg-details">
        <summary>{{ $t('ledger.diagnostics') }}</summary>
        <code>{{ detail }}</code>
      </details>
    </div>
  </div>
</template>
