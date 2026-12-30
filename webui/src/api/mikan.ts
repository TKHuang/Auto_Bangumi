import type {
  BindRssResult,
  MikanAccountStatus,
  MikanApiError,
  MikanCatalog,
  MikanDetail,
  MikanEpisodePage,
  MikanLanguage,
  MikanSearchResult,
  MikanSubscribeResult,
  MikanUnsubscribeResult,
  SubscriptionSource,
  UnsubscribeCardBody,
  UnsubscribeCardResult,
} from '#/mikan';
import type { Shown } from '#/shown';

/** Every Mikan call answers its own errors on screen: no generic toast. */
const quiet = { suppressErrorMessage: true };

/**
 * The interceptor rejects a 422 with the response body and anything else
 * with `{status, msg_en, msg_zh, detail}`; a network failure has neither.
 */
export function toMikanError(err: unknown): MikanApiError {
  const e = (err ?? {}) as Record<string, any>;
  const body: Record<string, any> =
    (e.detail && typeof e.detail === 'object' ? e.detail : null) ??
    (typeof e.status === 'number' ? {} : e);
  return {
    status: typeof e.status === 'number' ? e.status : body.error_code ? 422 : 0,
    error_code: body.error_code ?? null,
    msg_en: body.msg_en ?? e.msg_en ?? '',
    msg_zh: body.msg_zh ?? e.msg_zh ?? '',
    shared_bangumis: body.shared_bangumis,
    bangumi_id: body.bangumi_id,
    remote_state: body.remote_state,
    remote: body.remote,
    pending_bangumi_ids: body.pending_bangumi_ids,
  };
}

async function call<T>(request: () => Promise<{ data: T }>): Promise<T> {
  try {
    return (await request()).data;
  } catch (err) {
    throw toMikanError(err);
  }
}

/**
 * `call` for a subscribe or unsubscribe. Without an answer of the route's own
 * (the connection broke, or a proxy or a crash answered) the change may have
 * been made all the same.
 */
async function change<T>(request: () => Promise<{ data: T }>): Promise<T> {
  try {
    return await call(request);
  } catch (err) {
    const error = err as MikanApiError;
    if (!error.error_code && (error.status === 0 || error.status >= 500)) {
      error.remote_state = 'unknown';
    }
    throw error;
  }
}

export const apiMikan = {
  accountStatus() {
    return call(() =>
      axios.get<MikanAccountStatus>('api/v1/mikan/account/status', quiet)
    );
  },

  login(username: string, password: string) {
    return call(() =>
      axios.post<MikanAccountStatus>(
        'api/v1/mikan/account/login',
        { username, password },
        quiet
      )
    );
  },

  testLogin() {
    return call(() =>
      axios.post<MikanAccountStatus>('api/v1/mikan/account/test', null, quiet)
    );
  },

  logout() {
    return call(() =>
      axios.post<MikanAccountStatus>('api/v1/mikan/account/logout', null, quiet)
    );
  },

  bindRss() {
    return call(() =>
      axios.post<BindRssResult>('api/v1/mikan/account/bind-rss', null, quiet)
    );
  },

  stopFollowing(commandId: number) {
    return call(() =>
      axios.post<MikanAccountStatus>(
        `api/v1/mikan/open-commands/${commandId}/stop`,
        null,
        quiet
      )
    );
  },

  catalog(year?: number, season?: string) {
    const params = year && season ? { year, season } : {};
    return call(() =>
      axios.get<MikanCatalog>('api/v1/mikan/catalog', { params, ...quiet })
    );
  },

  search(q: string) {
    return call(() =>
      axios.get<MikanSearchResult>('api/v1/mikan/search', {
        params: { q },
        ...quiet,
      })
    );
  },

  detail(mikanId: number) {
    return call(() =>
      axios.get<MikanDetail>(`api/v1/mikan/bangumi/${mikanId}`, quiet)
    );
  },

  episodes(mikanId: number, subgroupId: number, take = 200) {
    return call(() =>
      axios.get<MikanEpisodePage>(`api/v1/mikan/bangumi/${mikanId}/episodes`, {
        params: { subgroup_id: subgroupId, take },
        ...quiet,
      })
    );
  },

  subscribe(body: {
    mikan_bangumi_id: number;
    subgroup_id: number | null;
    language: MikanLanguage;
    subgroup_name?: string;
  }) {
    return change(() =>
      axios.post<MikanSubscribeResult>(
        'api/v1/mikan/subscribe',
        { ...body, trigger_refresh: true },
        quiet
      )
    );
  },

  unsubscribe(body: {
    mikan_bangumi_id: number;
    subgroup_id: number | null;
    keep_bangumi: boolean;
    shown: Shown;
  }) {
    return change(() =>
      axios.post<MikanUnsubscribeResult>(
        'api/v1/mikan/unsubscribe',
        body,
        quiet
      )
    );
  },

  subscriptionOf(bangumiId: number) {
    return call(() =>
      axios.get<SubscriptionSource>(
        `api/v1/bangumi/${bangumiId}/subscription`,
        quiet
      )
    );
  },

  unsubscribeCard(bangumiId: number, body: UnsubscribeCardBody) {
    return change(() =>
      axios.post<UnsubscribeCardResult>(
        `api/v1/bangumi/${bangumiId}/unsubscribe`,
        body,
        quiet
      )
    );
  },

  refreshFeed(rssId: number) {
    return call(() =>
      axios.post<unknown>(`api/v1/rss/refresh/${rssId}`, null, quiet)
    );
  },
};
