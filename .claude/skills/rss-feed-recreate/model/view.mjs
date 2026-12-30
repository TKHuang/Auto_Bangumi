const status = { none: "正常", Success: "正常", Error: "錯誤", Recreating: "重建中（舊版留下的）" };

export const title = "重新訂閱一個 RSS 時，它的狀態";

const files = { there: "", owed: "，舊檔案待刪", gone: "，舊檔案已刪", left: "，有舊檔案刪不掉，已列給你看" };

export const state = (v) => {
  if (v.sub === "inTx") return "重新訂閱中（還沒存檔）";
  if (v.sub === "working") return `重新訂閱中（新番劇已存${files[v.files]}），RSS 狀態：${status[v.status]}`;
  const held = v.feedLock === "sub" ? "，這個 RSS 仍被鎖住" : "";
  return `RSS 狀態：${status[v.status]}${files[v.files]}${held}`;
};

const labels = {
  SubStart: "你按下重新訂閱",
  SubRefused: "畫面已過期或有檔案正在搬，拒絕重新訂閱",
  SubReplaces: "換成新番劇，記下要刪的舊檔案",
  RemovalRuns: "刪掉舊檔案",
  SubFinish: "重新訂閱完成",
  SubFail: "重新訂閱失敗",
  RefreshListsFeeds: "排程更新開始",
  RefreshFetchFails: "抓取失敗",
  RefreshPipelineDone: "更新加入新種子",
  RefreshDone: "抓取完成",
  Restart: "程式重啟",
};

export const step = (action, from, to) => {
  if (action === "Restart" && from.sub !== "working") return null;
  if (action === "RefreshLocks") {
    return to.ref === "processing" ? "更新開始處理這個 RSS" : "RSS 重建中，更新跳過它";
  }
  return labels[action] ?? action;
};
