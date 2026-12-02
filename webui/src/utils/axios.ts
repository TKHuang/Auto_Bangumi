import Axios from 'axios';
import type { AxiosError, AxiosResponse } from 'axios';
import type { ApiError, StatusCode } from '#/api';
import { noteWrite } from '@/utils/fresh-read';
import { STALE_VIEW, announceStaleView } from '@/utils/stale-view';

export const axios = Axios.create({
  withCredentials: true,
});

// Any request but a read may have changed data, whether it worked or not
// (a batch can fail partway), so cached lists read before it are stale.
function noteIfWrite(method: string | undefined) {
  if (method && !['get', 'head', 'options'].includes(method.toLowerCase())) {
    noteWrite();
  }
}

axios.interceptors.response.use(
  (res: AxiosResponse) => {
    noteIfWrite(res.config?.method);
    return res;
  },
  (err: AxiosError<Omit<ApiError, 'status'>>) => {
    noteIfWrite(err.config?.method);
    const status = err.response?.status as StatusCode;
    const msg_en = err.response?.data.msg_en ?? '';
    const msg_zh = err.response?.data.msg_zh ?? '';
    const error_type = err.response?.data.error_type;
    const suppressErrorMessage = Boolean(
      (err.config as any)?.suppressErrorMessage
    );

    const message = useMessage();
    const { returnUserLangText } = useMyI18n();

    const errorMsg = returnUserLangText({
      en: msg_en,
      'zh-CN': msg_zh,
    });

    const { isLoggedIn } = useAuth();

    switch (status) {
      /** token 过期 */
      case 401:
        // The session ended; a list cached in it must not outlive it.
        noteWrite();
        isLoggedIn.value = false;
        if (errorMsg) message.error(errorMsg);
        break;
      /** 资源未找到 */
      case 404:
        if (!suppressErrorMessage && errorMsg) message.error(errorMsg);
        break;
      /** 执行失败 */
      case 406:
        if (errorMsg) message.error(errorMsg);
        break;
      /** 冲突 (如重复订阅) */
      case 409:
        if (
          error_type === STALE_VIEW ||
          (err.response?.data as { error_code?: string })?.error_code ===
            STALE_VIEW
        ) {
          // The page this change came from is out of date: say so in plain
          // words, whoever sent it, and let every page reload what it shows.
          message.warning(useMyI18n().t('notify.stale_view'));
          announceStaleView();
          break;
        }
        if (!suppressErrorMessage && errorMsg) message.error(errorMsg);
        break;
      /** 验证失败 (如解析失败需要手动输入) */
      case 422:
        // Pass full response data for special error types (e.g., bangumi_parsing_failed)
        // Don't show generic error message - let the caller handle it
        return Promise.reject(err.response?.data);
      case 500:
      case 502:
      case 503:
      case 504:
        // Don't logout on server errors — they don't invalidate the session.
        // Prefer the structured msg_en / msg_zh the API may surface (e.g. for
        // downloader-unreachable cases) over the generic fallback.
        if (!suppressErrorMessage) {
          message.error(
            errorMsg ||
              returnUserLangText({
                en: 'Server error!',
                'zh-CN': '服务器错误！',
              })
          );
        }
        break;
    }

    const error = {
      status,
      msg_en,
      msg_zh,
      ...(error_type ? { error_type } : {}),
      // The whole body, for callers that read a machine code and its fields
      // (the Mikan routes' error_code, shared_bangumis, ...).
      detail: err.response?.data,
    };

    return Promise.reject(error);
  }
);
