const place = (v) => {
  if (v.lost) return "檔案不在硬碟上";
  if (v.moving !== 0) return "搬移中";
  if (v.folder !== v.title) return "還在舊資料夾";
  if (v.file[1] === 0) return "原始檔名";
  // 特別篇不受偏移影響。
  const number = v.special ? 0 : v.offset;
  if (v.file[1] !== v.title || v.file[2] !== number) return "舊規則的檔名";
  return "資料夾和檔名都符合規則";
};
const statusLabel = {
  pending: "待整理",
  done: "已改名",
  standby: "待命，這一集用別的版本",
  conflict: "等你處理",
  error: "失敗，會自動再試",
};

export const title = "一顆 torrent 的檔案位置、檔名和改名狀態";

export const state = (v) => `${statusLabel[v.status]}／${place(v)}`;

const labels = {
  EditSaves: "你改規則並存檔",
  RenameAgain: "你按重新命名",
  RetryConflict: "你按重試",
  Forgotten: "種子從 qBittorrent 消失",
  DiskLoses: "檔案從硬碟上消失",
  OwnerTakes: "你把種子收回自己用",
  HandsOver: "你把種子交給 AutoBangumi",
  Uncategorised: "你拿掉種子的分類",
  OtherNames: "另一個種子也用同一個檔案",
  OtherLeaves: "那個種子不在了",
  DiskGoes: "媒體庫的硬碟斷線",
  DiskComes: "硬碟接回來",
  OtherPlaced: "別的版本放進這一集",
  OtherGone: "這一集沒有使用中的檔案了",
  Completes: "下載完成",
  MoveLands: "檔案搬到",
  StepReads: "整理開始，讀規則",
  StepMoves: "要求 qBittorrent 搬移",
  StepNames: "要求 qBittorrent 改檔名",
  StepLooks: "讀回實際狀況",
  StepWrites: "結果存檔",
  Raises: "看不到硬碟，這一輪先不動",
  Crash: "程式中斷",
};
export const step = (action) => labels[action] ?? action;
