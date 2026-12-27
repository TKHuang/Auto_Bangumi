export interface JellyfinSettings {
  url: string;
  has_key: boolean;
  library_id: string;
  enabled: boolean;
  after_download: boolean;
  periodic: boolean;
  interval_hours: number;
  traditional: boolean;
}

export type JellyfinSettingsUpdate = Omit<JellyfinSettings, 'has_key'> & {
  /** Blank keeps the saved key, as long as the URL is unchanged. */
  api_key: string;
};

export interface JellyfinLibrary {
  id: string;
  name: string;
}

export interface JellyfinScanResult {
  scanned: number;
  repaired: number;
  pending: number;
  failed: number;
}

export interface JellyfinHistoryItem {
  id: number;
  series: string;
  episode: string;
  before: string;
  after: string;
  created_at: string;
  undone: boolean;
}
