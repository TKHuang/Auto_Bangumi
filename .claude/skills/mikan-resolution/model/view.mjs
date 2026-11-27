export const title = "RSS 裡一顆新 torrent 怎麼變成番劇的一集";

const torrent = (v) => {
  if (v.torrentRow) return v.queued ? "已建 torrent，卻還在待解析" : "已建 torrent";
  if (v.queued) {
    if (v.cache === "ok") return "Mikan 已解析，卻還在待解析";
    if (v.cache === "non_mikan") return "待解析：不是 Mikan 頁面，等你手動";
    return "待解析：Mikan 沒回應，會重試";
  }
  const idle = v.pipe === "idle" && v.drain === "idle";
  if (idle && v.cache === "ok" && v.bangumi && v.bangumiExcludes) return "被番劇的過濾規則擋下";
  if (idle && (v.cache === "failed" || v.cache === "non_mikan") && v.globallyFiltered)
    return "沒解析到又被全域過濾，丟掉";
  return "還沒處理";
};

export const state = (v) => torrent(v);

const labels = {
  RefreshSeesItem: "RSS 更新看到它",
  DrainPicksRow: "重試工作拿起它",
  Resolve: "問 Mikan",
  Unresolved: "Mikan 沒給答案",
  Finalize: "建立番劇和 torrent",
  ManualResolve: "你手動解析",
};
export const step = (action) => labels[action] ?? action;
