export const title = "在 WebUI 退訂又重訂一部 Mikan 番時，檔案會不會被刪錯";

const kind = { sub: "訂閱", unsub: "退訂" };
const phase = { waiting: "排隊中", answered: "Mikan 已回覆，等本機處理", done: "完成" };

export const state = (v) => {
  const login = v.loggedIn ? "已登入" : "已登出";
  const files = v.card.files ? "檔案在" : "檔案已刪";
  const reqs = v.reqs.map((r) => `${kind[r.kind]}#${r.ver}：${phase[r.phase]}`).join("；");
  return `Mikan：${kind[v.remote]}；${login}；卡片 #${v.card.id}（${files}）${reqs ? `；${reqs}` : ""}`;
};

const labels = {
  Ask: "你按下訂閱／退訂",
  Take: "（舊版）等了一下才拿到請求序號",
  Send: "送到 Mikan",
  Local: "本機處理（佇列內）",
  Logout: "登出 Mikan",
  Login: "登入 Mikan",
  Replace: "這張卡被刪掉，另一張卡出現",
};

export const step = (action) => labels[action] ?? action;
