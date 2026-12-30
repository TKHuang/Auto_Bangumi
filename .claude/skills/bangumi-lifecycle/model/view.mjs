const merges = (v) => Object.values(v.merges ?? {});
const isLoser = (v, r) => merges(v).some((m) => m.l === r && !m.undone);
const downloads = (v, r) => v.exists[r] && v.active[r] && !v.deleted[r] && !v.pending[r];

export const title = "一條番劇規則的一生（看規則 1）";

export const state = (v) => {
  const r = 1;
  if (!v.exists[r]) return "還沒存";
  if (isLoser(v, r)) return "已合併到另一部";
  if (v.pending[r]) return v.deleted[r] ? "待審核又被停用（哪個列表都看不到）" : "待審核";
  if (v.deleted[r]) return "已停用（灰色卡片）";
  return v.active[r] ? "啟用中，會下載" : "看起來啟用，其實不下載";
};

export const group = (v) => (downloads(v, 1) ? "會下載新集數" : "不會下載");
export const colors = { "會下載新集數": "teal", "不會下載": "tan" };

const labels = {
  RefreshCreates: "RSS 更新找到這部番",
  UserCreates: "你加入這部番（加 RSS、訂閱或手動解析）",
  ActivatePending: "你在待審核清單按啟用",
  FirstRead: "讀到它自己的訂閱源",
  Disable: "你停用它",
  SubscribeCheck: "你訂閱這部番（排隊中，決定要復活哪張或新增）",
  SubscribeWrite: "訂閱寫入",
  EnableCheck: "你按啟用（排隊中，檢查中）",
  EnableWrite: "啟用寫入",
  Unsubscribe: "你取消訂閱（不保留卡片）",
  UnsubscribeKeep: "你取消訂閱（保留卡片，停用）",
  Merge: "你把它合併到另一部",
  Undo: "你撤銷合併",
  HardDelete: "你刪除它",
};
export const step = (action) => labels[action] ?? action;
