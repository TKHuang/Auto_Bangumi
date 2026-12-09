// @vitest-environment jsdom
/**
 * Item 31: the file the owner kept over a discarded download plays as the
 * episode's official video with no torrent (`torrent_id` null, an empty
 * `torrent_name` and `group_name`). The version center names it by its
 * file and says it is the existing file, never `undefined`, `#null` or an
 * empty tag.
 */
import { createPinia, setActivePinia } from 'pinia';
import { mount } from '@vue/test-utils';
import { beforeEach, describe, expect, it } from 'vitest';
import LedgerFile from './ledger-file.vue';
import { makeFile, makeLedgerMember } from './ledger.fixtures';
import { memberFileName } from '@/utils/ledger';
import { useMyI18n } from '@/hooks/useMyI18n';

localStorage.setItem('lang', 'zh-CN');
await useMyI18n().ready;
const say = (key: string) => useMyI18n().i18n.global.t(key);

const kept = makeLedgerMember(2, {
  torrent_id: null,
  torrent_name: '',
  bangumi_id: null,
  group_name: '',
  label: '初版 #1',
  disposition: 'kept',
  file_state: 'ready',
  is_active: true,
  file_size: 502,
  file: makeFile({
    file_ref: 9,
    file_id: 'VP7LqjgrPG1n2mL6K8dW4z5oo2',
    name: '转生就是剑 第二季 S02E09.mp4',
    source_rel_path: '',
    size: 502,
    mime_type: 'video/mp4',
    attempt_id: null,
  }),
});

describe('a kept file as the official video', () => {
  beforeEach(() => setActivePinia(createPinia()));

  it('is named by its file and tagged as the existing file', () => {
    const wrapper = mount(LedgerFile, {
      props: { member: kept },
      global: { stubs: { teleport: true } },
    });

    expect(wrapper.find('.lg-file__name').text()).toBe(
      '转生就是剑 第二季 S02E09.mp4'
    );
    expect(wrapper.find('[data-testid=kept-file]').text()).toBe(
      say('ledger.kept_file')
    );
    expect(wrapper.findAll('.vs-chip')).toHaveLength(1);
    expect(wrapper.text()).not.toMatch(/undefined|null|NaN/);
    expect(memberFileName(kept)).toBe('转生就是剑 第二季 S02E09.mp4');
  });

  it('leaves a download with its group tag', () => {
    const wrapper = mount(LedgerFile, {
      props: { member: makeLedgerMember(3) },
      global: { stubs: { teleport: true } },
    });

    expect(wrapper.find('[data-testid=kept-file]').exists()).toBe(false);
    expect(wrapper.find('.vs-chip').text()).toBe('字幕组3');
  });
});
