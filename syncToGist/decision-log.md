# Decision Log

## Share only top-level note content

- `#share` is a body marker that can appear anywhere in a top-level note. Export removes only that marker; blog markers remain owned by their separate pipeline.
- An exact `#block` marker anywhere in a note overrides direct and linked publication. If the note has a prior Gist, the sync deletes it before clearing the local `gist_url` and `live` metadata.
- Gist and teleport processing is limited to top-level Markdown files in `~/notes`. Nested repository and workflow files are outside the publication boundary.
- Screen raw body markers before parsing frontmatter so malformed unshared notes cannot block the run. Selected or linked notes still require valid metadata and fail visibly when malformed.
- Resolve readable wikilinks against slugged filenames rather than requiring link text to match the on-disk stem exactly.
- Skip a Gist sync when another process holds the notes repository lock. The next scheduled run catches up without accumulating blocked sync processes behind long-running writers.

## A note's Gist is recorded outside the note

- Generated notes lose the sync's frontmatter: the spending report is rewritten from scratch every hour, and message notes are deleted when nothing links them and recreated on the next message. Trusting only `gist_url` made each rewrite create another secret Gist; by Dec 2026 this had left over 700 "spending report" Gists.
- The sync keeps a note-path → Gist ID record in the ignored `data/note-gists.json` and restores the link from it when a synced note has none. A `gist_url` in frontmatter still wins and updates the record, so renamed notes keep their Gist, and their old path stops claiming it.
- A Gist deleted on GitHub but still named in the record or frontmatter fails silently (`writeGist` ignores update errors), so cleanup must keep every Gist the record or any note names.
