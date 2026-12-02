import type { ApiSuccess } from '#/api';

/** A change that ran outside its queue in production: logged, not refused. */
export interface QueueWarning {
  at: string;
  message: string;
}

export const apiProgram = {
  /**
   * 重启
   */
  async restart() {
    const { data } = await axios.post<ApiSuccess>('api/v1/restart');
    return data;
  },

  /**
   * 启动
   */
  async start() {
    const { data } = await axios.post<ApiSuccess>('api/v1/start');
    return data;
  },

  /**
   * 停止
   */
  async stop() {
    const { data } = await axios.post<ApiSuccess>('api/v1/stop');
    return data;
  },

  /**
   * 状态
   */
  async status() {
    const { data } = await axios.get<{
      status: boolean;
      version: string;
      queue_warnings?: QueueWarning[];
    }>('api/v1/status');

    return data!;
  },

  /**
   * 终止
   */
  async shutdown() {
    const { data } = await axios.post<ApiSuccess>('api/v1/shutdown');
    return data;
  },
};
