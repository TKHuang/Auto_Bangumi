# 整個資料夾的刪除／搬移：擁有權太早判斷

Status: ready-for-agent
Blocked by: 05

來源：04 的獨立審查（gpt-6.2-astra），是 04 造成的回歸。

04 之前，PikPak 會在真正把整個資料夾丟進垃圾桶或搬走的前一刻，才查資料庫確認「這個資料夾裡有沒有別的種子的檔案」。04 改成由呼叫端在呼叫下載器之前先算好 `TrackedTorrent.owns_folder`。如果在等 PikPak 回應的這段時間，另一個字幕組剛好把同一季的新種子寫進同一個資料夾，舊的判斷結果就過期了。審查重現：刪除或停用字幕組 A 時，會把字幕組 B 也在用的 `SeasonFolder` 整個丟進垃圾桶；系列改名時，會把 B 的檔案一起搬走，但 B 在資料庫裡的路徑還是舊的。基準版這三種情況都會保護資料夾。重現腳本：`sh /tmp/ab-step04-QryfOv/run.sh`。

建議：擁有權改在「真的要動整個資料夾的那一刻」才判斷。例如由呼叫端傳入一個 async 判斷函式（`folder_is_ours(path) -> bool`，背後查 `TorrentRepository`），PikPak 在動整個資料夾前才呼叫它。這樣下載器仍然不 import 資料庫，判斷時間點也和 04 之前一樣。要等 05 把 `pikpak.py` 拆完後，再在新的檔案結構上修，並補一個會重現這個競態的回歸測試。

## Comments
