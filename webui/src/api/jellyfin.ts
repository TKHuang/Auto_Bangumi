import type {
  JellyfinHistoryItem,
  JellyfinLibrary,
  JellyfinScanResult,
  JellyfinSettings,
  JellyfinSettingsUpdate,
} from '#/jellyfin';

/** The Jellyfin panel shows its own errors: no generic toast. */
const quiet = { suppressErrorMessage: true };

export const apiJellyfin = {
  async getSettings() {
    const { data } = await axios.get<JellyfinSettings>(
      'api/v1/jellyfin/settings',
      quiet
    );
    return data;
  },

  async updateSettings(settings: JellyfinSettingsUpdate) {
    const { data } = await axios.put<JellyfinSettings>(
      'api/v1/jellyfin/settings',
      settings,
      quiet
    );
    return data;
  },

  async test(url: string, apiKey: string) {
    const { data } = await axios.post<{ libraries: JellyfinLibrary[] }>(
      'api/v1/jellyfin/test',
      { url, api_key: apiKey },
      quiet
    );
    return data.libraries;
  },

  async scan() {
    const { data } = await axios.post<JellyfinScanResult>(
      'api/v1/jellyfin/scan',
      null,
      // Fetching the remote metadata can take minutes.
      { ...quiet, timeout: 0 }
    );
    return data;
  },

  async history() {
    const { data } = await axios.get<JellyfinHistoryItem[]>(
      'api/v1/jellyfin/history',
      quiet
    );
    return data;
  },

  async undo(id: number) {
    const { data } = await axios.post<{ ok: true }>(
      `api/v1/jellyfin/history/${id}/undo`,
      null,
      quiet
    );
    return data;
  },
};
