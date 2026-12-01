import type { RSS } from '#/rss';
import type { Torrent } from '#/torrent';
import type { ApiSuccess } from '#/api';
import type { BangumiAPI } from '#/bangumi';

export interface PendingTorrentPreview {
  name: string;
  url: string;
  homepage: string;
  filter: boolean;
  hash: string | null;
}

export const apiRSS = {
  async get(options?: { silent?: boolean }) {
    const { data } = await axios.get<RSS[]>(
      'api/v1/rss',
      options?.silent ? ({ suppressErrorMessage: true } as any) : undefined
    );
    return data!;
  },

  async add(
    rss: RSS,
    options?: {
      officialTitle?: string;
      season?: number;
      groupName?: string;
      skipBangumi?: boolean;
    }
  ) {
    // Build query params
    const params = new URLSearchParams();
    if (options?.officialTitle) {
      params.append('official_title', options.officialTitle);
    }
    if (options?.season !== undefined) {
      params.append('season', String(options.season));
    }
    if (options?.groupName) {
      params.append('group_name', options.groupName);
    }
    if (options?.skipBangumi) {
      params.append('skip_bangumi', 'true');
    }

    const queryString = params.toString();
    const url = queryString
      ? `api/v1/rss/add?${queryString}`
      : 'api/v1/rss/add';

    const { data } = await axios.post<ApiSuccess & { rss_id?: number }>(
      url,
      rss
    );
    return data;
  },

  /** `quiet`: the caller shows the failure, so the server error is not shown too. */
  async delete(rss_id: number, file = false, quiet = false) {
    const { data } = await axios.delete<ApiSuccess>(
      `api/v1/rss/delete/${rss_id}`,
      { params: { file }, suppressErrorMessage: quiet } as any
    );
    return data!;
  },

  async deleteMany(rss_list: number[], file = false) {
    const { data } = await axios.post<ApiSuccess>(
      `api/v1/rss/delete/many`,
      rss_list,
      { params: { file } }
    );
    return data!;
  },

  async disable(rss_id: number) {
    const { data } = await axios.patch<ApiSuccess>(
      `api/v1/rss/disable/${rss_id}`
    );
    return data!;
  },

  async disableMany(rss_list: number[]) {
    const { data } = await axios.post<ApiSuccess>(
      `api/v1/rss/disable/many`,
      rss_list
    );
    return data!;
  },

  async update(rss_id: number, rss: RSS) {
    const { data } = await axios.patch<ApiSuccess>(
      `api/v1/rss/update/${rss_id}`,
      rss
    );
    return data!;
  },

  async enableMany(rss_list: number[]) {
    const { data } = await axios.post<ApiSuccess>(
      `api/v1/rss/enable/many`,
      rss_list
    );
    return data!;
  },

  async refreshAll() {
    const { data } = await axios.post<ApiSuccess>('api/v1/rss/refresh/all');
    return data!;
  },

  async refresh(rss_id: number) {
    const { data } = await axios.post<ApiSuccess>(
      `api/v1/rss/refresh/${rss_id}`
    );
    return data!;
  },

  async getTorrent(rss_id: number) {
    const { data } = await axios.get<Torrent[]>(
      `api/v1/rss/torrent?rss_id=${rss_id}`
    );
    return data!;
  },

  async recreate(
    rss_id: number,
    manualOverride?: {
      officialTitle?: string;
      season?: number;
      groupName?: string;
    }
  ) {
    // Build query params for manual override
    const params = new URLSearchParams();
    if (manualOverride?.officialTitle) {
      params.append('official_title', manualOverride.officialTitle);
    }
    if (manualOverride?.season !== undefined) {
      params.append('season', String(manualOverride.season));
    }
    if (manualOverride?.groupName) {
      params.append('group_name', manualOverride.groupName);
    }

    const queryString = params.toString();
    const url = queryString
      ? `api/v1/rss/recreate/${rss_id}?${queryString}`
      : `api/v1/rss/recreate/${rss_id}`;

    const { data } = await axios.post<BangumiAPI[]>(url);
    return data!;
  },

  // The badges keep their last counts when this fails, so it shows no error.
  /** Every feed's pending count, keyed by the feed id as a string. */
  async getPendingCounts() {
    const { data } = await axios.get<{ counts: Record<string, number> }>(
      'api/v1/rss/pending-counts',
      { suppressErrorMessage: true } as any
    );
    return data!;
  },

  async getPendingBangumi(rss_id: number) {
    const { data } = await axios.get<BangumiAPI[]>(
      `api/v1/rss/${rss_id}/pending`
    );
    return data!;
  },

  async getPendingTorrentPreview(
    rss_id: number,
    bangumi_id: number,
    filter: string
  ) {
    const { data } = await axios.get<PendingTorrentPreview[]>(
      `api/v1/rss/aggregate/pending/${rss_id}/${bangumi_id}/torrents`,
      { params: { _filter: filter } }
    );
    return data!;
  },

  /** Bangumi no longer pending review in this feed are skipped. */
  async removePending(rss_id: number, bangumi_ids: number[]) {
    const { data } = await axios.delete<
      ApiSuccess & { data: { removed: number } }
    >(`api/v1/rss/aggregate/pending/${rss_id}`, { data: bangumi_ids });
    return data!;
  },
};
