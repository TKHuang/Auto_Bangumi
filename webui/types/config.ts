import type { TupleToUnion } from './utils';
import type { ReplacedFileAction } from './episode-version';

/** 下载方式 */
export type DownloaderType = ['qbittorrent'];
/** rss parser 源 */
export type RssParserType = ['mikan'];
/** rss parser 方法 */
export type RssParserMethodType = ['tmdb', 'mikan', 'parser'];
/** rss parser 语言 */
export type RssParserLang = ['zh', 'en', 'jp'];
/** 重命名方式 */
export type RenameMethod = ['normal', 'pn', 'advance', 'none'];
/** 代理类型 */
export type ProxyType = ['http', 'https', 'socks5'];
/** 通知类型 */
export type NotificationType = ['telegram', 'server-chan', 'bark', 'wecom'];

export interface Program {
  rss_time: number;
  rename_time: number;
  webui_port: number;
}

export interface Downloader {
  type: TupleToUnion<DownloaderType> | 'pikpak';
  host: string;
  username: string;
  password: string;
  path: string;
  ssl: boolean;
}
export interface RssParser {
  enable: boolean;
  type: TupleToUnion<RssParserType>;
  token: string;
  custom_url: string;
  filter: Array<string>;
  language: TupleToUnion<RssParserLang>;
  parser_type: TupleToUnion<RssParserMethodType>;
}
export interface BangumiManage {
  enable: boolean;
  eps_complete: boolean;
  eps_complete_from_source: boolean;
  rename_method: TupleToUnion<RenameMethod>;
  group_tag: boolean;
  remove_bad_torrent: boolean;
  auto_upgrade_release: boolean;
  auto_upgrade_silent_repost: boolean;
  replaced_file_action: ReplacedFileAction;
  notify_version_conflict: boolean;
}
export interface Log {
  debug_enable: boolean;
}
export interface Proxy {
  enable: boolean;
  type: TupleToUnion<ProxyType>;
  host: string;
  port: number;
  username: string;
  password: string;
}
export interface Notification {
  enable: boolean;
  type: 'telegram' | 'server-chan' | 'bark' | 'wecom';
  token: string;
  chat_id: string;
}

/** Mikan site settings; the login itself never lives in the config. */
export interface Mikan {
  base_url: string;
  timeout_seconds: number;
  max_concurrent: number;
  min_interval_ms: number;
  health_ok_window_hours: number;
  health_down_threshold_hours: number;
}

export interface Config {
  program: Program;
  downloader: Downloader;
  rss_parser: RssParser;
  bangumi_manage: BangumiManage;
  log: Log;
  proxy: Proxy;
  notification: Notification;
  mikan: Mikan;
}

export const initConfig: Config = {
  program: {
    rss_time: 0,
    rename_time: 0,
    webui_port: 0,
  },
  downloader: {
    type: 'qbittorrent',
    host: '',
    username: '',
    password: '',
    path: '',
    ssl: false,
  },
  rss_parser: {
    enable: true,
    type: 'mikan',
    token: '',
    custom_url: '',
    filter: [],
    language: 'zh',
    parser_type: 'parser',
  },
  bangumi_manage: {
    enable: true,
    eps_complete: true,
    eps_complete_from_source: true,
    rename_method: 'normal',
    group_tag: true,
    remove_bad_torrent: true,
    auto_upgrade_release: true,
    auto_upgrade_silent_repost: true,
    replaced_file_action: 'trash',
    notify_version_conflict: true,
  },
  log: {
    debug_enable: false,
  },
  proxy: {
    enable: false,
    type: 'http',
    host: '',
    port: 0,
    username: '',
    password: '',
  },
  notification: {
    enable: false,
    type: 'telegram',
    token: '',
    chat_id: '',
  },
  mikan: {
    base_url: 'https://mikanani.me',
    timeout_seconds: 10,
    max_concurrent: 2,
    min_interval_ms: 500,
    health_ok_window_hours: 1,
    health_down_threshold_hours: 24,
  },
};
