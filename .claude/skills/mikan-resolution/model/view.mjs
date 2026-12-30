export const title = "RSS 裡一顆新 torrent 怎麼變成番劇的一集";

const said = {
  stored: "已建 torrent，下次更新會下載",
  held: "已建 torrent，番劇等你審核",
  filtered: "被番劇的過濾規則擋下",
  disabled: "番劇的規則已停用，沒加入",
  deselected: "你之前沒勾選它，不下載",
};

const torrent = (v) => {
  if (v.queued) {
    if (v.cache === "ok" || v.named) return "已知道是哪部番劇，卻還在待解析";
    if (v.cache === "non_mikan") return "待解析：不是 Mikan 頁面，等你手動";
    return "待解析：Mikan 沒回應，會重試";
  }
  if (v.said !== "nothing") return said[v.said];
  const idle = v.pipe === "idle" && v.drain === "idle";
  if (idle && (v.cache === "failed" || v.cache === "non_mikan") && v.globallyFiltered)
    return "沒解析到又被全域過濾，丟掉";
  return "還沒處理";
};

export const state = (v) => torrent(v);

const labels = {
  RefreshSeesItem: "RSS 更新看到它",
  DrainPicksRow: "重試工作拿起它",
  Resolve: "查 Mikan 快取",
  Answered: "Mikan 回答",
  Turn: "決定它去哪",
  ManualResolve: "你手動解析",
  OwnerChangesCard: "你改了番劇的規則",
};
export const step = (action) => labels[action] ?? action;
