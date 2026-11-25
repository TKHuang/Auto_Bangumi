# 05 — WebUI

範圍：`webui/src/components/ab-rss-recreate.vue`（1004 行：script 524、template 382、style 92）、`ab-ar-manage.vue`（842 行）。

## 發現：單筆和聚合各一套狀態與模板

`ab-rss-recreate.vue` 同時維護 `bangumi: Ref<BangumiRule | null>`（L28，「single-bangumi mode」）和 `bangumiList: Ref<BangumiRule[]>`（L31，「aggregate」），並用 `isAggregate = computed(() => bangumiList.value.length > 1)`（L32）切換。所以只有一筆的清單會被當成單筆模式，改走另一個 ref。模板裡有兩大塊幾乎平行的分支：L559 起是單筆（約 135 行），L694 起是聚合（約 200 行）。送出時在 L466 再分一次岔。這和後端 `subscribe_season` / `subscribe_batch` 的重複（見 02 發現 5）是同一個問題在前端的投影。

**建議做法：** 只保留 `bangumiList`，單筆就是長度為 1 的清單。把每一筆的編輯卡片抽成 `ab-rss-recreate-item.vue`，聚合模式只是一個 `v-for`，再加上展開／收合。後端改成單一 `subscribe(items)` 之後，前端也只需要呼叫一個 API。這樣可以刪掉 `bangumi` ref、`isAggregate`，以及其中一整塊模板，檔案大約能降到 600 行以下。

`ab-ar-manage.vue` 和 `ab-rss-recreate.vue` 去掉空行後有 143 行相同（`difflib`），主要是規則欄位的編輯 UI。抽出上面的 item 元件時，應該讓兩者共用。

## 驗證狀態

只做了靜態閱讀和行數比對，沒有在瀏覽器裡實際操作這兩個元件。
