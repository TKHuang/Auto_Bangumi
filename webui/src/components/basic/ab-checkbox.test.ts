// @vitest-environment jsdom
import { mount } from '@vue/test-utils';
import { describe, expect, it } from 'vitest';
import AbCheckbox from './ab-checkbox.vue';

describe('ab-checkbox', () => {
  it('is a checkbox to assistive tech, not a switch', async () => {
    const box = mount(AbCheckbox, { props: { modelValue: false } });
    const control = box.find('[aria-checked]');
    expect(control.attributes('role')).toBe('checkbox');
    expect(control.attributes('aria-checked')).toBe('false');
    await control.trigger('click');
    expect(box.emitted('update:modelValue')?.[0]).toEqual([true]);
  });
});
