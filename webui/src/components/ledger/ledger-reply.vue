<script lang="ts" setup>
import type { ItemReply } from '@/store/ledger';
import {
  FILL_CODES,
  KNOWN_CODES,
  KNOWN_PROBLEMS,
  LEGACY_CODES,
  resultTone,
} from '@/utils/ledger';

const props = defineProps<{
  reply?: ItemReply;
  /** The op stopped for its season scope with the old video in recovery/. */
  heldInRecovery?: boolean;
}>();

const { t, returnUserLangText } = useMyI18n();

function problemText(code: string) {
  return KNOWN_PROBLEMS.has(code)
    ? t(`ledger.problem.${code}`)
    : t('ledger.problem.unknown', { code: code || '—' });
}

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
  if (reply.code === 'still_inventorying' || reply.code === 'attempt_failed') {
    const key = `ledger.reply.${reply.code}_${reply.action === 'recheck' ? 'recheck' : 'confirm'}`;
    return {
      tone,
      label,
      text: t(key, { problem: problemText(reply.detail) }),
    };
  }
  if (reply.result === 'done' && reply.action === 'recheck') {
    return { tone, label, text: t('ledger.reply.rechecked') };
  }
  if (reply.result === 'done' && reply.action === 'confirm_files') {
    return { tone, label, text: t('ledger.reply.confirmed') };
  }
  let text = '';
  if (
    reply.action === 'legacy_fill' &&
    reply.result !== 'needs_owner' &&
    FILL_CODES.has(reply.code ?? '')
  ) {
    text = t(`ledger.fill.code.${reply.code}`);
  } else if (reply.action === 'legacy_fill' && reply.result === 'done') {
    const others = reply.followups ?? [];
    const left = others.filter((f) => f.result !== 'done').length;
    text =
      left > 0
        ? t('ledger.fill.left_waiting', { count: left })
        : others.length > 0
          ? t('ledger.fill.done_shelved')
          : t('ledger.fill.done');
  } else if (
    reply.action.startsWith('legacy_') &&
    LEGACY_CODES.has(reply.code ?? '')
  ) {
    text = t(`ledger.legacy.code.${reply.code}`);
  } else if (reply.code === 'left_confirmed_season' && props.heldInRecovery) {
    text = t('ledger.code.left_confirmed_season_held');
  } else if (reply.code) {
    if (KNOWN_CODES.has(reply.code)) text = t(`ledger.code.${reply.code}`);
    else if (KNOWN_PROBLEMS.has(reply.code)) text = problemText(reply.code);
    else text = t('ledger.code.unknown', { code: reply.code });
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
