const t = 1;

const torrent = (v) => {
  if (v.ref === "submitted" && v.refRow === t) return "已送出，還沒記錄";
  if (v.task[t] === 0) return v.recorded[t] ? "檔案已刪除" : "等待下載";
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
  `${torrent(v)}；${bangumi(v)}${v.dwf === "idle" ? "" : "；停用並刪檔進行中"}`;

const labels = {
  RefreshPicks: "更新挑中它",
  RefreshLocks: "更新挑中它",
  RefreshReads: "更新挑中它",
  RefreshSubmits: "更新送給下載器",
  RefreshRecords: "更新寫下結果",
  RefreshAdopts: "下載器已有這個任務，記下它的資料夾",
  RefreshClearsFolder: "下載器沒有這個任務，清掉舊資料夾",
  DwfLocks: "你按停用並刪除檔案",
  DwfReads: "你按停用並刪除檔案",
  DwfDeletes: "下載器刪掉任務",
  DwfCommits: "停用存檔",
  DisableKeepingFiles: "你停用（保留檔案）",
  Enable: "你啟用",
  Undo: "你撤銷合併",
};
export const step = (action) => labels[action] ?? action;
