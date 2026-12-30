/** A row of a Torrents list (a feed's or a bangumi's). */
export interface Torrent {
  id: number;
  name: string;
  url: string;
  downloaded: boolean;
  hash: string | null;
  /** The downloader's own state, or one the server names (`queued`, `refused`, `archived`, `missing`, `downloader_unreachable`, ...). */
  status: string;
  /** 0 to 1. */
  progress: number;
  /** `refused` only: the cloud's words. */
  refusal?: string;
  /** `downloader_unreachable` only. */
  downloader_error?: string;
}
