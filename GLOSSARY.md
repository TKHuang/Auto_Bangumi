# AutoBangumi

AutoBangumi follows anime feeds, downloads each episode once and keeps one playable video per episode under a name a media library understands.

## Language

### Shows and feeds

**Series**:
One anime season, whoever releases it.
_Avoid_: Show, anime

**Bangumi**:
The owner's subscription to one **Series** from one subgroup. The homepage shows it as a card; its filter and naming settings are its rule.
_Avoid_: Subscription

**Owner**:
The person who runs AutoBangumi and answers what it does not decide by itself.
_Avoid_: User, admin

**First read**:
Reading a **Bangumi**'s own feed for the first time after the **Owner** subscribed or activated it, for the episodes it already lists. The **Bangumi** owes it until it is done.
_Avoid_: Backfill (reading that feed again later), collect

**Pending torrent**:
A torrent of a feed whose **Series** is not known yet.
_Avoid_: Unresolved item, enrichment

### Downloads

**Waiting torrent**:
One that is saved and still to be sent to the downloader.
_Avoid_: Pending torrent (its **Series** is not known), queued

**Sent torrent**:
One the downloader was given and was not yet seen holding. It is downloaded only once it is **Held**.
_Avoid_: Added, submitted, completed

**Held torrent**:
One the downloader was seen to have.
_Avoid_: Downloaded (its files may still be arriving)

### Downloads with PikPak

**Download attempt**:
One sending of a torrent to PikPak and what came of it. Downloading a torrent again is a new attempt.
_Avoid_: Task (PikPak's own job), download

**Inbox**:
The folder beside the library where every **Download attempt** arrives, each in a folder of its own.
_Avoid_: Staging, temp folder

**Manifest**:
The files a torrent promises, from its `.torrent` or as the **Owner** confirmed them.
_Avoid_: File list, listing (what the cloud shows)

**Attempt note**:
What a **Download attempt** remembers between two looks at it.
_Avoid_: Problem detail, inventory note

**Refused send**:
A **Download attempt** PikPak did not accept, so no task exists.
_Avoid_: Failed download

### Episodes and versions

**Episode slot**:
The place of one episode in a season. It has one **Official name** and any number of versions.
_Avoid_: Episode row

**Official name**:
The one name an episode's playing video has in its Season folder, such as `Title S01E10`.
_Avoid_: Target name, final name

**Official video**:
The video that holds an episode's **Official name** and plays.
_Avoid_: Current file, active file

**Shelf**:
Where an episode's other versions are kept. Nothing on it is deleted without the **Owner**.
_Avoid_: Archive, backup

**Cut**:
One of several videos of the same episode in one release, such as a TV and an uncensored one.
_Avoid_: Edition, variant

**Waiting release**:
A release of an episode that already has an **Official video**, kept in the **Inbox** until the **Owner** decides.
_Avoid_: Conflict, duplicate

**Legacy video**:
An **Official video** from before the **File ledger**, of which only the name is known.
_Avoid_: Old file

**Binding**:
The **Owner** confirming which cloud file a **Legacy video** is.
_Avoid_: Matching, linking

### Collections

**Collection**:
One torrent with videos of two or more episodes, shown and answered as one thing. Also called a pack.
_Avoid_: Batch (several answers sent together), season pack

**Standing**:
What is known of the video an episode of a **Collection** plays now: none, lost, unsure or found.
_Avoid_: Status (the **Collection**'s own)

**Held file**:
A **Collection**'s file that may be of an episode whose **Standing** is lost, also when its copies cannot be told apart. It may be the only copy, so no answer trashes it.
_Avoid_: Protected file, kept file (one the **Owner** chose to keep)

**Inbox leftover**:
A file that stays in the **Inbox** after its **Download attempt** was given up, its card was deleted, or the **Owner** gave up trashing it, listed as it was last seen until it is trashed or the **Owner** renames its download folder or takes that out of the **Inbox**. A **Waiting release** shown with its episode is not one.
_Avoid_: Kept file (one the **Owner** chose to keep), orphan

### The file ledger

**File ledger**:
The record of every PikPak file AutoBangumi put somewhere, and of each change it makes to one.
_Avoid_: File database, history

**Op**:
One decision about files, automatic or the **Owner**'s, carried out as a fixed set of **Steps**.
_Avoid_: Job, task, transaction

**Step**:
One change to one file within an **Op**. It is done only once a later look shows the file where the step puts it.
_Avoid_: Action, move

**Placement**:
Where AutoBangumi put a file and saw it arrive.
_Avoid_: Location, path

**Sighting**:
What PikPak last showed of a file. It never changes a **Placement**.
_Avoid_: State, presence

**Open write**:
A change sent to PikPak that may still take effect. While a file has one, nothing else is done to it.
_Avoid_: Pending request, in-flight call

**Stopped op**:
An **Op** that waits for the **Owner** because what it saw leaves no safe next **Step**.
_Avoid_: Failed op, stuck op

**Stop record**:
What a **Stopped op** saw when it stopped, such as who holds a name or where a file was last seen.
_Avoid_: Error message

**Removal**:
Downloads the **Owner** took away with their files. The decision is made at once; the files follow once the download has stopped, unless the **Owner** gives that up. It takes only what AutoBangumi put there.
_Avoid_: Purge (the **Op** that does it with PikPak), cleanup

**Left file**:
A file of a **Removal** that is still on the disk although qBittorrent has let its torrent go. Only the **Owner** can delete it.
_Avoid_: Orphan, leftover

**Discard**:
The **Owner** ending a **Stopped op** instead of finishing it, for example a download given up in favour of the file already under the **Official name**, or a **Removal** or a reject whose remaining files stay where they are.
_Avoid_: Reject (sending a **Waiting release** to the trash), abandon (giving up a **Download attempt**)
