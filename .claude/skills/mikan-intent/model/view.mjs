export const title = "在 WebUI 訂閱或退訂 Mikan 字幕組，回應遺失或重啟後兩邊會不會對不上";

const kind = { sub: "訂閱", unsub: "退訂" };
const phase = {
  clicked: "已按下",
  asked: "已記下，等著送出",
  sending: "送往 Mikan，等回應",
  answered: "Mikan 已回覆，等本機處理",
  done: "請求結束",
};
const sent = { no: "沒送出過", recent: "剛送出", old: "送出已久" };

const values = (v) => (Array.isArray(v) ? v : Object.values(v));

export const state = (v) => {
  const sides = values(v.remote)
    .map((r, i) => `字幕組 ${i + 1}：Mikan ${kind[r]}、卡片${values(v.cards)[i].on ? "啟用" : "停用"}`)
    .join("；");
  const reqs = v.reqs.map((r) => `${kind[r.kind]}字幕組 ${r.sub}（${phase[r.phase]}）`);
  const open = values(v.cmds).map((c) => `未完成：${kind[c.kind]}字幕組 ${c.sub}（${sent[c.sent]}）`);
  return [sides, v.loggedIn ? "已登入" : "已登出", ...reqs, ...open].join("；");
};

const labels = {
  Click: "你按下訂閱／退訂",
  Ask: "佇列內核對並記下要做的事",
  Send: "送到 Mikan",
  Apply: "Mikan 處理了",
  Vanish: "請求沒有到達 Mikan",
  Answer: "收到 Mikan 的回覆",
  Lose: "沒收到 Mikan 的回覆",
  Local: "本機處理（佇列內），並劃掉記下的事",
  Look: "每分鐘查看：讀 Mikan 現在的狀態",
  Conclude: "依看到的狀態處理完，或確定 Mikan 沒做而放棄",
  Age: "送出已超過五分鐘",
  Restart: "AutoBangumi 重啟",
  Logout: "登出 Mikan",
  Login: "登入 Mikan",
  Edit: "別的分頁改了這張卡",
  Replace: "這張卡被刪掉，另一張卡出現",
};

export const step = (action) => labels[action] ?? action;
