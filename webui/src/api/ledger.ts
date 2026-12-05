import type {
  BatchItem,
  BatchReply,
  LedgerAttention,
  LedgerDecision,
  LedgerOpSummary,
  LedgerEpisode,
  LedgerOverview,
  LegacyProbe,
  LegacySwap,
  OpAction,
} from '#/ledger';
import { toDecision, toLedgerError } from '@/utils/ledger-errors';

const quiet = { suppressErrorMessage: true };

/** Every ledger POST waits on the cloud; a batch may take tens of seconds. */
export const LEDGER_WRITE_TIMEOUT = 10 * 60_000;
const write = { ...quiet, timeout: LEDGER_WRITE_TIMEOUT };

/**
 * A decision whatever its HTTP status: 409, 422 and 404 carry the same body
 * as 200 and 202. Anything else is thrown: whether it ran is unknown.
 */
async function decision(url: string, body?: object): Promise<LedgerDecision> {
  try {
    const { data } = await axios.post<LedgerDecision>(url, body, write);
    return data;
  } catch (error) {
    const reply = toDecision(error);
    if (reply) return reply;
    throw toLedgerError(error);
  }
}

export const apiLedger = {
  async overview(params: { bangumiId?: number; waitingOnly?: boolean } = {}) {
    const { data } = await axios.get<LedgerOverview>('api/v1/ledger/versions', {
      ...quiet,
      params: {
        bangumi_id: params.bangumiId,
        waiting_only: params.waitingOnly,
      },
    });
    return data;
  },

  async episode(slotId: number) {
    const { data } = await axios.get<
      LedgerEpisode & { ops: LedgerOpSummary[] }
    >(`api/v1/ledger/versions/${slotId}`, quiet);
    return data;
  },

  async attention() {
    const { data } = await axios.get<LedgerAttention>(
      'api/v1/ledger/attention',
      quiet
    );
    return data;
  },

  async legacySwaps() {
    const { data } = await axios.get<{ swaps: LegacySwap[] }>(
      'api/v1/ledger/legacy-swaps',
      quiet
    );
    return data.swaps;
  },

  async decide(items: BatchItem[]) {
    try {
      const { data } = await axios.post<BatchReply>(
        'api/v1/ledger/decisions',
        { items },
        write
      );
      return data;
    } catch (error) {
      throw toLedgerError(error);
    }
  },

  answerOp(opId: number, action: OpAction) {
    return decision(`api/v1/ledger/ops/${opId}/${action}`);
  },

  retrySubtitles(slotId: number) {
    return decision(`api/v1/ledger/episodes/${slotId}/retry-subtitles`);
  },

  answerAttempt(attemptId: number, action: 'recheck' | 'abandon') {
    return decision(`api/v1/ledger/attempts/${attemptId}/${action}`);
  },

  /** Confirm exactly the files the page listed (`candidates.fingerprint`). */
  confirmFiles(attemptId: number, fingerprint: string) {
    return decision(`api/v1/ledger/attempts/${attemptId}/confirm-files`, {
      fingerprint,
    });
  },

  assignEpisode(attemptId: number, episode: number) {
    return decision(`api/v1/ledger/attempts/${attemptId}/assign-episode`, {
      episode,
    });
  },

  /** Read the episode's Season folder; nothing in the cloud changes. */
  auditLegacy(slotId: number) {
    return decision(`api/v1/ledger/episodes/${slotId}/legacy-audit`);
  },

  /** Bind the one file the page showed (`audit.fingerprint`). */
  bindLegacy(
    slotId: number,
    body: {
      member_id: number;
      file_id: string;
      fingerprint: string;
      shown_slot_version: number;
    }
  ) {
    return decision(`api/v1/ledger/episodes/${slotId}/legacy-bind`, body);
  },

  /**
   * Put the one waiting release the owner picked under the official name of
   * an episode whose old version has no file ID and whose audit found no
   * video there. The server reads the Season folder again first.
   */
  fillLegacy(
    slotId: number,
    body: {
      member_id: number;
      shown_active_member_id: number;
      fingerprint: string;
      shown_slot_version: number;
    }
  ) {
    return decision(`api/v1/ledger/episodes/${slotId}/legacy-fill`, body);
  },

  async probeSwap(swapId: number) {
    try {
      const { data } = await axios.post<{ probe: LegacyProbe }>(
        `api/v1/ledger/legacy-swaps/${swapId}/probe`,
        undefined,
        write
      );
      return data.probe;
    } catch (error) {
      throw toLedgerError(error);
    }
  },

  restoreSwap(swapId: number) {
    return decision(`api/v1/ledger/legacy-swaps/${swapId}/restore`);
  },

  /** Leave a leftover swap as it is: only its row is noted, nothing moves. */
  dismissSwap(swapId: number) {
    return decision(`api/v1/ledger/legacy-swaps/${swapId}/dismiss`);
  },
};
