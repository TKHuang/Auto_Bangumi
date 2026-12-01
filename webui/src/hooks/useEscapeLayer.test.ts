// @vitest-environment jsdom
import { effectScope, nextTick, ref } from 'vue';
import { describe, expect, it } from 'vitest';
import { openEscapeLayers, useEscapeLayer } from './useEscapeLayer';

function esc() {
  window.dispatchEvent(new KeyboardEvent('keydown', { key: 'Escape' }));
}

function layer(open = true) {
  const show = ref(open);
  const scope = effectScope();
  scope.run(() => useEscapeLayer(show, () => (show.value = false)));
  return { show, scope };
}

describe('useEscapeLayer', () => {
  it('closes only the layer opened last, one per Esc', async () => {
    const outer = layer();
    const inner = layer();

    esc();
    await nextTick();
    expect([outer.show.value, inner.show.value]).toEqual([true, false]);

    esc();
    expect(outer.show.value).toBe(false);
    expect(openEscapeLayers()).toBe(0);
    outer.scope.stop();
    inner.scope.stop();
  });

  it('keeps Esc from other window listeners while a layer is open', () => {
    const seen: string[] = [];
    const listener = () => seen.push('page');
    window.addEventListener('keydown', listener);
    const one = layer();

    esc();
    expect(seen).toEqual([]);
    esc();
    expect(seen).toEqual(['page']);
    window.removeEventListener('keydown', listener);
    one.scope.stop();
  });

  it('forgets a layer whose component went away', () => {
    const gone = layer();
    gone.scope.stop();
    expect(openEscapeLayers()).toBe(0);
  });
});
