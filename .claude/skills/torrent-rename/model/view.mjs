const fileLabel = (v) => {
  if (v.file[1] === 0) return "原始檔名";
  if (v.file[1] !== v.title) return "舊標題的檔名";
  if (v.file[2] !== v.offset) return "舊集數的檔名";
  return "檔名符合規則";
};
const statusLabel = { pending: "待改名", done: "已改名", conflict: "名稱衝突，等你處理" };

export const title = "一顆已下載 torrent 的改名狀態";

export const state = (v) => `${statusLabel[v.status]}／${fileLabel(v)}`;

const labels = {
  JobStarts: "排程改名開始",
  JobRenames: "下載器改檔名",
  JobCommits: "改名結果存檔",
  EditSaves: "你改規則並存檔",
  Retrigger: "你按重新改名",
  UserReads: "下載器改檔名",
  UserRenames: "下載器改檔名",
  UserCommits: "改名結果存檔",
  UserReleases: "改名結果存檔",
  RetryConflict: "你按重試衝突",
};
export const step = (action) => labels[action] ?? action;
