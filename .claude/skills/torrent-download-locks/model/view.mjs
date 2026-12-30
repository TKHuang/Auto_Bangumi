const t = 1;

const torrent = (v) => {
  if (v.ref === "submitted" && v.refRow === t) return "已送出，還沒記錄";
  if (v.task[t] === 0) return v.recorded[t] ? "檔案已刪除" : "等待下載";
  if (v.owed.includes(t)) return "舊檔案待刪";
  const where = v.recorded[t] ? v.recFolder[t] : v.owner[t];
  return where === v.task[t] ? "下載中" : "下載中，存放處記錯";
};

const bangumi = (v) => {
  const b = v.owner[t];
  const who = b === 1 ? "合併後的番劇" : "撤銷後的原番劇";
  if (v.deleted[b]) return `${who}：已停用`;
  return v.active[b] ? `${who}：啟用中` : `${who}：看起來啟用，不下載`;
};

export const title = "排程更新送出 torrent 時，你停用、刪檔或撤銷合併";

export const state = (v) =>
  `${torrent(v)}；${bangumi(v)}${v.fin === "idle" ? "" : "；正在刪除"}`;

const labels = {
  RefreshPicks: "更新挑中它",
  RefreshLocks: "更新挑中它",
  RefreshReads: "更新挑中它",
  RefreshSubmits: "更新送給下載器",
  RefreshRecords: "更新寫下結果",
  RefreshAdopts: "下載器已有這個任務，記下它的資料夾",
  RefreshClearsFolder: "下載器沒有這個任務，清掉舊資料夾",
  Decide: "你停用並刪除檔案（存檔並記下要刪的檔案）",
  TickTakes: "開始刪除",
  RefreshRemovesFirst: "送出前先刪掉舊檔案",
  RemovalDeletes: "下載器刪掉任務和檔案",
  RemovalDrops: "確認已刪除",
  RemovalStops: "刪除中斷，下次再刪",
  DisableKeepingFiles: "你停用（保留檔案）",
  Enable: "你啟用",
  Undo: "你撤銷合併",
};
export const step = (action) => labels[action] ?? action;
