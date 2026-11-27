const i = 1;

const session = (v) => {
  if (v.pc[i] === "loginEnsure" || v.pc[i] === "loginRecover") return "正在登入 PikPak";
  if (v.gen[i] !== v.live) return v.fileGen === v.live ? "被踢掉，但存檔裡有新登入" : "被踢掉（別處登入了）";
  return v.fresh[i] ? "登入有效" : "token 快過期";
};

const limit = (v) => (v.cooldown ? "，登入失敗冷卻中" : v.recoveryWindow ? "，10 分鐘內恢復登入過" : "");

export const title = "PikPak 登入（一個連線的角度）";

export const state = (v) => `${session(v)}${limit(v)}`;

const labels = {
  StartCall: "AutoBangumi 要呼叫 PikPak",
  EnsureValid: "檢查 token",
  Call: "呼叫 PikPak",
  Recover: "收到被踢的錯誤，恢復",
  LoginEnds: "登入結束",
  Retry: "重試呼叫",
  TokenExpires: "時間過去，token 快過期",
  Tick: "限制時間過去",
  ExternalLogin: "別的程式用同帳號登入",
};
export const step = (action) => labels[action] ?? action;
