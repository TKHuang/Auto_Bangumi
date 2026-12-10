// @vitest-environment jsdom
import { mount } from '@vue/test-utils';
import { describe, expect, it, vi } from 'vitest';
import AbRule from './ab-rule.vue';
import { ruleTemplate } from '#/bangumi';

vi.mock('@/hooks/useMyI18n', () => ({
  useMyI18n: () => ({ t: (key: string) => key }),
}));

function field(wrapper: ReturnType<typeof mount>, label: string) {
  const row = wrapper
    .findAll('.label-text')
    .find((node) => node.text() === label);
  if (!row) throw new Error(`no field ${label}`);
  return row.element.parentElement!.querySelector('input')!;
}

describe('ab-rule offset', () => {
  it('shows the episode offset, 0 by default, beside the season', () => {
    const wrapper = mount(AbRule, {
      props: { rule: { ...ruleTemplate, id: 5 } },
      global: { stubs: { NDynamicTags: true } },
    });

    const offset = field(wrapper, 'homepage.rule.offset');
    expect(offset.type).toBe('number');
    expect(offset.value).toBe('0');
    const labels = wrapper.findAll('.label-text').map((node) => node.text());
    expect(labels.indexOf('homepage.rule.offset')).toBe(
      labels.indexOf('homepage.rule.season') + 1
    );
  });

  it('saves a new offset into the rule as a number', async () => {
    const rule = { ...ruleTemplate, id: 5 };
    const wrapper = mount(AbRule, {
      props: { rule },
      global: { stubs: { NDynamicTags: true } },
    });

    const offset = field(wrapper, 'homepage.rule.offset');
    offset.value = '-12';
    offset.dispatchEvent(new Event('input'));

    expect(rule.offset).toBe(-12);
  });
});

describe('ab-rule while the show is being moved', () => {
  it('locks title, year, season and offset, and nothing else', () => {
    const wrapper = mount(AbRule, {
      props: { rule: { ...ruleTemplate, id: 5 }, locationLocked: true },
      global: { stubs: { NDynamicTags: true } },
    });

    for (const label of [
      'homepage.rule.official_title',
      'homepage.rule.year',
      'homepage.rule.season',
      'homepage.rule.offset',
    ]) {
      expect(field(wrapper, label).disabled).toBe(true);
    }
  });

  it('leaves them editable otherwise', () => {
    const wrapper = mount(AbRule, {
      props: { rule: { ...ruleTemplate, id: 5 } },
      global: { stubs: { NDynamicTags: true } },
    });

    expect(field(wrapper, 'homepage.rule.season').disabled).toBe(false);
    expect(field(wrapper, 'homepage.rule.offset').disabled).toBe(false);
  });
});
