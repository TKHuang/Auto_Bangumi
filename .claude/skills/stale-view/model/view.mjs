export const title = "從舊畫面送出刪除時，會不會刪到沒看到的番劇";

const where = { none: null, on: "在這個 RSS", off: "在別的 RSS", gone: "已刪" };

export const state = (v) => {
  const cards = Object.entries(v.card)
    .filter(([, c]) => where[c.st])
    .map(([id, c]) => `#${id} v${c.ver} ${where[c.st]}`)
    .join("；");
  const page = v.page.open
    ? `對話框開著（${v.page.versions ? "帶版本" : "舊分頁，沒有版本"}）`
    : "對話框關著";
  const asked = v.cmd.open ? "；已請 Mikan 退訂，等本機處理" : "";
  return `${cards}；${page}${asked}`;
};

const labels = {
  Open: "你打開刪除確認對話框",
  RefreshAdds: "排程更新在這個 RSS 加了一張卡",
  Edit: "別處修改了一張卡（換 RSS 或改設定）",
  EditShow: "別處改了同一部番的標題或季度",
  OtherDelete: "別處刪了一張卡",
  Confirm: "你按下確認（伺服器核對畫面，相符就刪除並記下要刪的檔案）",
  AskMikan: "你按下退訂（伺服器核對畫面，相符就記下並請 Mikan 退訂）",
  MikanLocal: "Mikan 退訂了（再核對一次卡片，相符才處理）",
};

export const step = (action) => labels[action] ?? action;
