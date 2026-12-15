# PermBot Privacy Policy

**Last updated:** December 14, 2026

PermBot ("the bot") is a Discord bot run by an individual ("the operator", "we"). This policy explains what the bot stores, what it only processes in passing, who else receives data, and how you can get your data removed.

The short version:

- The bot stores Discord IDs and the things you deliberately give it (playlists, poll votes, event RSVPs, AFK notes), plus moderation records created by server staff.
- If a server has a moderation log set up, the bot copies deleted and edited messages into that server's private log channel.
- Some commands send text to outside services (YouTube, SoundCloud, LRCLIB, Google Translate).
- The bot never records voice, never sells data, and shows no ads.

---

## 1. Who this policy covers

- **Members** of any server that has added PermBot.
- **Server administrators** who configure it.

Each server's administrators decide which features are switched on (moderation log, tickets, applications, anti-raid). They are responsible for telling their members which ones are in use.

---

## 2. Information the bot stores

All stored data is kept in files on the operator's computer. The table lists everything.

| Feature | What is stored | How long |
| --- | --- | --- |
| Server setup | Server, channel, category and role IDs; anti-raid and automatic filter settings; ticket, application, temporary-voice and role-panel configuration; Rust clan settings (server name, alert role) | Until an administrator changes it or the operator deletes it |
| Warnings | The warned member's user ID, the reason, the date, and the ID and display name of the staff member who issued it | Until an administrator runs `!clearwarns` for that member |
| Playlists and favorites | Your user ID, playlist names, and each track's title, artist, link and length | Until you delete it with `!playlist delete` or `!deletemydata` |
| AFK status | Your user ID, your AFK note, your display name and previous nickname, and the time you set it | Deleted automatically the next time you send a message |
| Events | The creator's user ID, the title, description and times, and the user IDs of everyone who answered Going, Maybe or Declined | Until the creator or an administrator deletes the event |
| Polls | The question and options, the creator's user ID and display name, and each voter's user ID with their choice | Deleted when the poll is ended |
| Support tickets | The opener's user ID, ticket number, subject and opening time | Deleted when the ticket is closed |
| Clan applications | The applicant's user ID, application number and status | Deleted when the application is accepted, denied or closed |
| Temporary voice rooms | The room owner's user ID and creation time | Deleted when the room is removed |
| Rust raid targets | The target's name, map grid, notes, and the display name of the member who logged it | Until it is removed |

**Backups.** Once a day the bot makes a ZIP copy of the files above and keeps the 30 most recent copies. Data you delete can therefore remain in older backups until they rotate out, normally about 30 days. Only the bot operator can create or download backups.

---

## 3. Information the bot handles but does not keep on disk

**Messages.** The bot reads messages as they arrive so that it can respond to commands and notice when an AFK member is mentioned. A limited number of recent messages are held in memory so that deletions and edits can be logged (see below). They are not written to the bot's files.

**Automatic filters.** A server's administrators can switch on filters for invite links, mass mentions and message floods. While they are on, each message is checked as it arrives. A message that trips a filter is deleted, a flood can lead to a 60-second timeout, and a note naming the member and the filter is posted to the server's private moderation log. The bot keeps only short-lived timing counters in memory for this and does not save message text.

**Deleted and edited messages.** If a server's administrators have set a moderation log channel, the bot posts a copy of every deleted or edited message from that server into it. The copy includes the author's name and ID, the channel, the message text (up to about 1,000 characters), and links to any attachments. Mentions inside the message are flagged as possible "ghost pings". These copies live in that server's private Discord channel, under the control of its administrators, not in the bot's files.

**Ticket transcripts.** When a support ticket is closed, the bot builds a text transcript of up to 500 messages from the ticket channel (author names and IDs, message text, attachment links). It sends one copy to the server's private moderation log, if one is set, and one copy by direct message to the person who opened the ticket. The bot does not keep the transcript.

**Clan application answers.** The application form asks for age and timezone, console and hours, preferred roles, activity level and game experience. The answers are posted in a private channel that only the applicant, the server's reviewer role and its administrators can see. That channel is deleted when the application is decided or closed. The answers are not saved in the bot's files. Do not enter anything you are not comfortable sharing with that server's staff.

**New members.** If a server has anti-raid protection switched on, the bot checks each new member's account creation date. It may post the member's username, ID and account age to the private moderation log, and it may remove new members automatically while a raid lockdown is active.

**Profile lookups.** `!userinfo`, `!avatar` and `!serverinfo` display information Discord already provides about a member or server (name, ID, roles, join date, avatar). `!userinfo` shows a member's warning count only when a server administrator runs it.

**Error reports.** If a command fails unexpectedly, the bot posts the technical error, the command name, and the user and channel involved to a private `#error-logs` channel in that server.

**Voice.** The bot only plays audio into voice channels. It does not listen to, record or store anything said in voice.

**Console logs.** The bot prints operational messages on the operator's computer while it runs, such as a search that failed. These are not saved to a file.

---

## 4. Outside services

Some commands need another service to work. The request comes from the bot's computer, so the service sees the bot's internet address, not yours. The bot does not send your Discord ID or username to any of them.

| Service | When | What is sent |
| --- | --- | --- |
| Discord | Always | Everything the bot does happens through Discord and is subject to Discord's own privacy policy |
| YouTube and SoundCloud | `!play` or `!playnext` when the song is not in the local library | The song name or link you typed |
| LRCLIB (lrclib.net) | `!lyrics` | The song title |
| Google Translate | `!translate`, or right-click a message, then Apps, then Translate | The text being translated. This can be another member's message if someone asks the bot to translate it |
| Google Calendar | Only if you click the "Add to Google Calendar" link on an event | The event title, description and time, as part of the link |

QR codes are generated on the bot's computer. Nothing is sent to a QR service.

The operator does not sell or rent data, does not share it with advertisers, and does not use it for analytics, profiling or training AI models.

---

## 5. How data is protected

- Data files are stored on the operator's computer and are not encrypted. The folder may be included in the operator's personal cloud file backup.
- Backups are kept in the same place as the data files. Only the bot operator can create or download them; a download is sent to the operator by Discord direct message.
- Moderation commands and setup commands require the Administrator permission in the server.
- A moderation log channel must be hidden from regular members when it is set up, and the bot creates its error log channel as a private channel.
- No system is perfectly secure. If the operator learns of a breach affecting stored data, they will tell the administrators of the affected servers.

---

## 6. Your choices

You can already remove some data yourself:

- **Playlists:** `!playlist delete <name>` removes a playlist.
- **AFK status:** it clears itself the next time you send a message.
- **Poll votes:** press your chosen option again to withdraw your vote while the poll is open.
- **Events:** the creator can remove an event with `!event delete <id>`; you can change your RSVP at any time.
- **See your data:** `!mydata` or `/mydata` privately sends you everything the bot holds under your user ID.
- **Delete your data:** `!deletemydata` or `/deletemydata` removes your playlists, favorites, AFK status, poll votes and event RSVPs once you confirm. It does not remove warnings, open tickets or applications, events or polls you created, or copies in older backups, which rotate out in about 30 days.

For anything those commands do not cover, contact the bot operator (section 9). Requests are normally handled within 30 days.

**Warnings** are moderation records kept by a server's staff. Ask that server's administrators to clear them; the operator will not remove them without the server's agreement unless the law requires it.

**Message copies and transcripts** in a server's moderation log are controlled by that server's administrators. Ask them to delete those.

**Leaving a server or removing the bot** does not delete stored data automatically. Ask the operator if you want it removed.

---

## 7. Age

Discord requires users to be at least 13, or older where local law says so. PermBot is not intended for anyone younger. If you believe a child under the minimum age has given information to the bot, contact the operator and it will be deleted.

---

## 8. Changes to this policy

If the bot starts collecting or sharing something new, this page will be updated and the date at the top will change. Continuing to use the bot after a change means you accept the updated policy.

---

## 9. Contact

For questions or data requests, contact the bot owner directly on Discord. If you do not know who that is, ask an administrator of the server where you use the bot.
