import { flushPromises } from '@vue/test-utils';
import { describe, expect, it, vi } from 'vitest';
import { useMessage } from './useMessage';

const { shown, createMessageApi } = vi.hoisted(() => {
  const shown: string[] = [];
  const createMessageApi = vi.fn(() => ({
    success: (text: string) => shown.push(`success:${text}`),
    error: (text: string) => shown.push(`error:${text}`),
    warning: (text: string) => shown.push(`warning:${text}`),
    info: (text: string) => shown.push(`info:${text}`),
  }));
  return { shown, createMessageApi };
});
vi.mock('@/hooks/lazy/discrete-message', () => ({ createMessageApi }));

describe('useMessage', () => {
  it('loads the message API with the first toast and keeps the order', async () => {
    const message = useMessage();
    expect(createMessageApi).not.toHaveBeenCalled();

    message.error('one');
    message.success('two');
    message.warning('three');
    await flushPromises();
    message.info('four');
    await flushPromises();

    expect(createMessageApi).toHaveBeenCalledTimes(1);
    expect(shown).toEqual([
      'error:one',
      'success:two',
      'warning:three',
      'info:four',
    ]);
  });
});
