import type { Torrent } from '#/torrent';

/** The statuses of a torrent whose files are not there. */
export const ABSENT_STATUSES: Readonly<Record<string, true>> = {
  missing: true,
  error: true,
  queued: true,
  refused: true,
};

const TAG_TYPES: Record<string, 'error' | 'info' | 'warning'> = {
  missing: 'error',
  error: 'error',
  refused: 'error',
  queued: 'info',
  downloading: 'info',
  archived: 'warning',
  downloader_unreachable: 'warning',
};

/**
 * How a Torrents list shows a row: its tag's colour and title (the cloud's
 * words for a refused send), and its percentage, null when the status has none.
 */
export function torrentLook(
  row: Pick<Torrent, 'status' | 'progress' | 'refusal'>
) {
  const { status, progress, refusal } = row;
  const hasProgress =
    !ABSENT_STATUSES[status] && status !== 'downloader_unreachable';
  return {
    type: TAG_TYPES[status] ?? ('success' as const),
    title: status === 'refused' ? refusal : undefined,
    percentage: hasProgress ? `${(progress * 100).toFixed(1)}%` : null,
  };
}
