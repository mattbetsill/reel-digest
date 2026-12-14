# Project ideas

Besides reels, reel-digest keeps your own project ideas in the same notes repo, so ideas and
the reels that would help them can be linked.

## Sending an idea

| You send | What happens |
|---|---|
| `/idea a recipe app that builds a shopping list from reels` | Added to the idea it's about, or a new idea |
| `/idea recipe-app: add pantry tracking` | Goes to that idea. The name before the colon must match an existing idea; otherwise the whole message is the text |
| `/idea` | Idea mode: everything you send (text or voice notes) until you've been quiet for `IDEA_WINDOW_S` (default 120 s) is saved together, as one idea |
| `/idea recipe-app:` | Idea mode for that idea |
| a voice note, outside idea mode | Two buttons: **Save as idea** or **Ask** |

If the agent can't tell which idea a message is about, it writes nothing and asks, with
buttons for the closest ideas and **New idea**. Sending a reel ends idea mode, and `/idea`
ends a reel's hint window.

Ideas are queued like reels, so a restart or a Claude usage limit delays them but doesn't
lose them. They don't count against `DAILY_REEL_CAP`. Voice notes use the same
transcription provider and daily audio budget as reels.

## The page

Each idea is `ideas/<slug>.md`:

- **Frontmatter:** title, status (`raw`, `exploring`, `building`, `shelved`, `done`),
  created, updated, tags.
- **Pitch, Features, Decisions, Open questions:** the agent folds each new message in. A
  changed decision keeps the old one, marked as replaced.
- **Related reels:** filed reels that would help this idea, one line each saying why.
- **Log:** every message, word for word and dated, newest first. reel-digest writes this
  itself, not the agent, so your words are never lost or rewritten.

`ideas/_index.md` lists every idea with its status and pitch, and is rebuilt after each
change. If the agent fails, the message is kept in `ideas/_unsorted.md` so you can send
it again.

## Reels and ideas

Links go both ways, and there's no limit on either side: one reel can help several ideas,
and an idea can collect many reels.

- **Filing a reel:** the filing agent checks it against every idea. For each one it would
  help concretely (a tool, technique, warning or example, not just a shared topic), it adds
  a "Fits your ideas" line to the note and a line to the idea's Related reels. The reply
  says "Fits your ideas: ...". The filing agent may change nothing else on idea pages;
  reel-digest undoes any other change.
- **Adding to an idea:** the idea agent searches all your filed reels, including ones saved
  before the idea existed, and updates the Related reels list.

## Commands

- `/ideas`: every idea, most recently updated first.
- `/ideas recipe`: one idea's pitch, open questions, related reels and latest messages.
- `/idea status recipe-app building`: set the status.
- `/undo`: also undoes the last idea change.
- Questions work across reels and ideas: "what have I got for my recipe app?"

From a shell: `reel-digest idea "text" [--to SLUG | --new]`.

## Privacy

The idea agent has no web search, because a search would send your idea's text out. It can
read the whole notes repo but write only idea pages, and never the log or the index. With
[notes sync](notes-remote.md), idea pages are pushed to your private remote like notes.
