import type {
  ApiMessage,
  EpisodeDetail,
  EpisodeSlot,
  LeftFiles,
  ResolveRequest,
  ResolveResult,
  SwapTrigger,
  SwitchResult,
  VersionConflict,
  VersionSwapRecord,
  WriteReply,
} from '#/episode-version';
import {
  parseApiMessage,
  parseRenameConflicts,
} from '@/utils/rename-conflicts';

const quiet = { suppressErrorMessage: true };

export const apiEpisodeVersions = {
  async listEpisodes(bangumiId: number) {
    const { data } = await axios.get<EpisodeSlot[]>(
      `api/v1/bangumi/${bangumiId}/episodes`
    );
    return data;
  },

  async getEpisode(slotId: number) {
    const { data } = await axios.get<EpisodeDetail>(
      `api/v1/bangumi/episodes/${slotId}`
    );
    return data;
  },

  async switchVersion(params: {
    slotId: number;
    memberId: number;
    slotVersion: number;
  }) {
    const { data } = await axios.post<WriteReply<SwitchResult>>(
      `api/v1/bangumi/episodes/${params.slotId}/switch`,
      { member_id: params.memberId, slot_version: params.slotVersion },
      quiet
    );
    return data;
  },

  async followLatest(params: { slotId: number; slotVersion: number }) {
    const { data } = await axios.post<WriteReply<SwitchResult>>(
      `api/v1/bangumi/episodes/${params.slotId}/follow-latest`,
      { slot_version: params.slotVersion },
      quiet
    );
    return data;
  },

  async retrySwap(swapId: number) {
    const { data } = await axios.post<WriteReply<{ swap_id: number }>>(
      `api/v1/bangumi/version-swaps/${swapId}/retry`,
      null,
      quiet
    );
    return data;
  },

  async cancelSwap(swapId: number) {
    const { data } = await axios.post<
      WriteReply<{ swap_id: number; step: 'cancelled' }>
    >(`api/v1/bangumi/version-swaps/${swapId}/cancel`, null, quiet);
    return data;
  },

  async listSwaps(
    params: { limit?: number; trigger?: SwapTrigger; bangumiId?: number } = {}
  ) {
    const { data } = await axios.get<{ swaps: VersionSwapRecord[] }>(
      'api/v1/bangumi/version-swaps',
      {
        params: {
          limit: params.limit ?? 20,
          trigger: params.trigger,
          bangumi_id: params.bangumiId,
        },
      }
    );
    return data.swaps;
  },

  async listConflicts(params: { bangumiId?: number } = {}) {
    const { data } = await axios.get<{ conflicts: VersionConflict[] }>(
      'api/v1/bangumi/version-conflicts',
      { params: { bangumi_id: params.bangumiId } }
    );
    return data.conflicts;
  },

  async resolveConflict(slotId: number, request: ResolveRequest) {
    const { data } = await axios.post<ResolveResult>(
      `api/v1/bangumi/version-conflicts/${slotId}/resolve`,
      request,
      quiet
    );
    return data;
  },

  async listRenameConflicts() {
    const { data } = await axios.get<unknown>(
      'api/v1/bangumi/rename-conflicts'
    );
    return parseRenameConflicts(data);
  },

  /** Puts one skipped torrent back for the next rename tick; never touches a file. */
  async retryRenameConflict(torrentId: number) {
    const { data } = await axios.post<unknown>(
      `api/v1/bangumi/rename-conflicts/${torrentId}/retry`,
      null,
      quiet
    );
    return parseApiMessage(data);
  },

  /** Files that stayed on the disk after qBittorrent let their torrents go. */
  async listLeftFiles() {
    const { data } = await axios.get<{ torrents: LeftFiles[] }>(
      'api/v1/bangumi/left-files'
    );
    return data.torrents;
  },

  /** Takes one torrent off that list; never touches a file. */
  async dismissLeftFiles(infoHash: string) {
    const { data } = await axios.post<ApiMessage>(
      `api/v1/bangumi/left-files/${infoHash}/dismiss`
    );
    return data;
  },

  /** Its episode takes the next complete release; never touches a file. */
  async letGoOfTorrent(torrentId: number) {
    const { data } = await axios.post<unknown>(
      `api/v1/bangumi/rename-conflicts/${torrentId}/let-go`,
      null,
      quiet
    );
    return parseApiMessage(data);
  },
};
