import { omit } from '@/utils/omit';
import type { BangumiAPI, BangumiRule } from '#/bangumi';
import type { ApiSuccess } from '#/api';
import type { Shown } from '#/shown';

function toRule(bangumi: BangumiAPI): BangumiRule {
  return {
    ...bangumi,
    filter: bangumi.filter.split(','),
    rss_link: bangumi.rss_link.split(','),
  };
}

export const apiBangumi = {
  /**
   * 获取所有 bangumi 数据
   * @returns 所有 bangumi 数据
   */
  async getAll() {
    const { data } = await axios.get<BangumiAPI[]>('api/v1/bangumi/get/all');
    return data.map(toRule);
  },

  /**
   * 获取每个 bangumi 已下载的集数 completed_count（依赖 downloader 状态，慢）
   * 与 getAll 分离，避免 PikPak 等慢速 downloader 阻塞卡片渲染。
   */
  async getCompletionStatus() {
    const { data } = await axios.get<Record<string, number>>(
      'api/v1/bangumi/completion-status'
    );
    return data;
  },

  /**
   * 获取指定 bangumiId 的规则
   * @param bangumiId  bangumi id
   * @returns 指定 bangumi 的规则
   */
  async getRule(bangumiId: number) {
    const { data } = await axios.get<BangumiAPI>(
      `api/v1/bangumi/get/${bangumiId}`
    );
    return toRule(data);
  },

  /**
   * 更新指定 bangumiId 的规则
   * @param bangumiId - 需要更新的 bangumi 的 id
   * @param bangumiRule
   * @returns 返回消息，以及保存后的规则（含新版本号）
   */
  async updateRule(
    bangumiId: number,
    bangumiRule: BangumiRule
  ): Promise<ApiSuccess & { data?: BangumiRule }> {
    const rule: BangumiAPI = {
      ...bangumiRule,
      filter: bangumiRule.filter.join(','),
      rss_link: bangumiRule.rss_link.join(','),
    };
    const post = omit(rule, ['id']);
    const { data } = await axios.patch<ApiSuccess & { data?: BangumiAPI }>(
      `api/v1/bangumi/update/${bangumiId}`,
      post,
      { suppressErrorMessage: true } as any
    );
    const { data: saved, ...msg } = data;
    return saved ? { ...msg, data: toRule(saved) } : msg;
  },

  /**
   * 删除指定 bangumiId 的数据库规则，会在重新匹配到后重建
   * @param bangumiId - 需要删除的 bangumi 的 id
   * @param file - 是否同时删除关联文件。
   * @param shown - 页面显示时这些规则的版本（`services/shown.py`）。
   * @returns axios 请求返回的数据
   */
  async deleteRule(bangumiId: number | number[], file: boolean, shown: Shown) {
    const url = 'api/v1/bangumi/delete';

    if (typeof bangumiId === 'number') {
      const { data } = await axios.delete<ApiSuccess>(`${url}/${bangumiId}`, {
        params: { file },
        data: { shown },
      });
      return data;
    } else {
      // DELETE /bangumi/delete with the ids and what the page showed of them
      const { data } = await axios.delete<ApiSuccess>(url, {
        data: { bangumi_id: bangumiId, shown },
        params: { file },
      });
      return data;
    }
  },

  /**
   * 删除指定 bangumiId 的规则。如果 file 为 true，则同时删除关联文件。
   * @param bangumiId - 需要删除规则的 bangumi 的 id。
   * @param file - 是否同时删除关联文件。
   * @param shown - 页面显示时这些规则的版本（`services/shown.py`）。
   * @returns axios 请求返回的数据
   */
  async disableRule(bangumiId: number | number[], file: boolean, shown: Shown) {
    const url = 'api/v1/bangumi/disable';

    if (typeof bangumiId === 'number') {
      const { data } = await axios.delete<ApiSuccess>(`${url}/${bangumiId}`, {
        params: { file },
        data: { shown },
      });
      return data;
    } else {
      // DELETE /bangumi/disable with the ids and what the page showed of them
      const { data } = await axios.delete<ApiSuccess>(url, {
        data: { bangumi_id: bangumiId, shown },
        params: { file },
      });
      return data;
    }
  },

  /**
   * 启用指定 bangumiId 的规则
   * @param bangumiId - 需要启用的 bangumi 的 id
   */
  async enableRule(bangumiId: number) {
    const { data } = await axios.patch<ApiSuccess>(
      `api/v1/bangumi/enable/${bangumiId}`
    );
    return data;
  },

  /**
   * 重置所有 bangumi 数据
   */
  async resetAll() {
    const { data } = await axios.delete<ApiSuccess>('api/v1/bangumi/reset/all');
    return data;
  },

  /**
   * 刷新所有没有海报的 bangumi 海报
   */
  async refreshPoster() {
    const { data } = await axios.post<ApiSuccess>(
      'api/v1/bangumi/refresh/poster/all'
    );
    return data;
  },

  /**
   * 获取指定 bangumiId 的种子状态
   * @param bangumiId
   */
  async getTorrentStatus(bangumiId: number) {
    const { data } = await axios.get<any[]>(
      `api/v1/bangumi/torrent/${bangumiId}`
    );
    return data;
  },

  /**
   * 重新下载指定 torrentId 的种子
   * @param torrentId
   */
  async downloadTorrent(torrent_id: number) {
    const { data } = await axios.post<ApiSuccess>(
      `api/v1/bangumi/torrent/download`,
      null,
      {
        params: {
          torrent_id,
        },
      }
    );
    return data;
  },

  /**
   * 激活待审核的 bangumi
   * @param bangumiId - 需要激活的 bangumi 的 id
   * @param filter - 可选的过滤器字符串
   * @returns axios 请求返回的数据
   */
  async activatePending(
    bangumiId: number,
    filter?: string,
    includedHashes?: string[],
    excludedHashes?: string[]
  ) {
    const body: Record<string, unknown> = {};
    if (filter !== undefined) body.filter = filter;
    if (includedHashes?.length) body.included_hashes = includedHashes;
    if (excludedHashes?.length) body.excluded_hashes = excludedHashes;
    const { data } = await axios.post<ApiSuccess>(
      `api/v1/bangumi/${bangumiId}/activate`,
      body
    );
    return data;
  },

  /**
   * 重新触发指定 bangumiId 的重命名流程
   * @param bangumiId - 需要重新命名的 bangumi 的 id
   * @returns axios 请求返回的数据
   */
  async retriggerRename(bangumiId: number) {
    const { data } = await axios.post<ApiSuccess>(
      `api/v1/bangumi/${bangumiId}/retrigger-rename`,
      null,
      { suppressErrorMessage: true } as any
    );
    return data;
  },

  /**
   * 从来源 RSS 回补指定 bangumiId 的缺漏集数
   * @param bangumiId - 需要回补的 bangumi id
   * @returns axios 请求返回的数据
   */
  async backfillSource(bangumiId: number) {
    const { data } = await axios.post<ApiSuccess>(
      `api/v1/bangumi/${bangumiId}/backfill-source`
    );
    return data;
  },
};
