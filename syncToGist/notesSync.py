import fcntl
import json
import os
import re
import traceback
from contextlib import contextmanager
from pathlib import Path

import frontmatter

from teleportWikilinks import create_backlinks
from utils import delete_gist, getConfig, writeGist


SHARE_TOKEN_PATTERN = re.compile(r"(?<![\w-])#share(?![\w-])")
BLOCK_TOKEN_PATTERN = re.compile(r"(?<![\w-])#block(?![\w-])")
# Hidden folders hold tooling, and assistant chat exports are private even when linked.
EXCLUDED_SUBFOLDERS = {"chatgpt-conversations"}
GIST_URL_PREFIX = "https://gist.github.com/"
# Maps each synced note's path to its Gist ID. Generators rewrite notes from scratch and
# delete and recreate them, dropping the frontmatter link, so the link can't be the only record.
NOTE_GISTS_PATH = Path(__file__).resolve().parent / "data/note-gists.json"


@contextmanager
def try_notes_repository_lock(directory):
    lock_path = Path(directory) / ".git/git_auto_commit.lock"
    with lock_path.open("a") as lock_file:
        try:
            fcntl.flock(lock_file, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            yield False
            return
        yield True


def note_slug(value):
    stem = os.path.basename(value.strip())
    if stem.lower().endswith(".md"):
        stem = stem[:-3]
    if "#" in stem:
        stem = stem.split("#", 1)[0]

    slug_chars = []
    previous_was_separator = False
    for character in stem.lower():
        if character.isalnum():
            slug_chars.append(character)
            previous_was_separator = False
        elif not previous_was_separator:
            slug_chars.append("-")
            previous_was_separator = True
    return "".join(slug_chars).strip("-")


def _iter_markdown_paths(directory: str):
    for folder, subfolders, filenames in os.walk(directory):
        is_root = folder == directory
        subfolders[:] = sorted(
            name
            for name in subfolders
            if not name.startswith(".")
            and not (is_root and name in EXCLUDED_SUBFOLDERS)
        )
        for filename in sorted(filenames):
            if filename.endswith(".md"):
                yield os.path.join(folder, filename)


def note_link_key(link_target):
    target = link_target.strip().split("#", 1)[0]
    return "/".join(note_slug(part) for part in target.split("/") if part.strip())


def build_note_lookup(relative_paths):
    lookup = {}
    # Root notes come first, so they win bare-name links shared with subfolder notes.
    for relative_path in sorted(relative_paths, key=lambda path: (path.count("/"), path)):
        lookup.setdefault(note_link_key(relative_path), relative_path)
        lookup.setdefault(note_slug(relative_path), relative_path)
    return lookup


def resolve_note_link(link_target, lookup):
    # A stale folder path still resolves by file name, as it did before subfolders synced.
    return lookup.get(note_link_key(link_target)) or lookup.get(note_slug(link_target))


def find_files_by_regex_on_content(root_folder, regexPattern):
    matching_files = []

    # Compile the regex pattern outside of the loop for efficiency
    compiled_pattern = re.compile(regexPattern)

    for filepath in _iter_markdown_paths(root_folder):
        with open(filepath, "r", encoding="utf-8", errors="ignore") as file:
            for line in file:
                if compiled_pattern.search(line):
                    matching_files.append(filepath)
                    break

    return matching_files


def has_share_token(content):
    return SHARE_TOKEN_PATTERN.search(content) is not None


def has_block_token(content):
    return BLOCK_TOKEN_PATTERN.search(content) is not None


def note_body_text(raw_content):
    if not raw_content.startswith("---"):
        return raw_content

    lines = raw_content.splitlines(keepends=True)
    for line_index, line in enumerate(lines[1:], start=1):
        if line.strip() == "---":
            return "".join(lines[line_index + 1 :])
    return raw_content


def strip_share_token(content):
    lines = []
    for line in content.split("\n"):
        if not has_share_token(line):
            lines.append(line)
            continue
        stripped_line = SHARE_TOKEN_PATTERN.sub("", line)
        stripped_line = re.sub(r"[ \t]{2,}", " ", stripped_line).strip()
        if stripped_line:
            lines.append(stripped_line)
    return "\n".join(lines)


def load_note(file_path):
    return frontmatter.load(file_path)


def getAllIndexNotes(directory):
    file_info_dict = {}

    for file_path in _iter_markdown_paths(directory):
        file_name = os.path.relpath(file_path, directory)
        with open(file_path, "r", encoding="utf-8", errors="ignore") as file:
            raw_content = file.read()
        if has_block_token(raw_content) or not has_share_token(
            note_body_text(raw_content)
        ):
            continue
        post = load_note(file_path)
        print(file_name)
        gist_url = post.metadata.get("gist_url", None)
        file_info_dict[file_name] = {
            "file_path": file_path,
            "gist_link": gist_url,
            "text": strip_share_token(post.content),
        }
    return file_info_dict


def getAllNotesLinkedFromIndexNotes(indexNotes, directory):
    file_info_dict = {}
    wikilink_pattern = r"\[\[(?P<filename>[^|\]]+?)(?:\|(?P<linkText>[^]]+))?\]\]"

    note_lookup = build_note_lookup(
        os.path.relpath(path, directory) for path in _iter_markdown_paths(directory)
    )

    for indexNoteName, file_info in indexNotes.items():
        text = file_info["text"]
        wikilinks = re.findall(wikilink_pattern, text)

        for wikilink in wikilinks:
            file_name = resolve_note_link(wikilink[0], note_lookup)

            if file_name:
                matching_file = os.path.join(directory, file_name)
                with open(
                    matching_file, "r", encoding="utf-8", errors="ignore"
                ) as file:
                    raw_content = file.read()
                if has_block_token(raw_content):
                    continue
                post = frontmatter.loads(raw_content)
                gist_url = post.metadata.get("gist_url", None)
                file_info_dict[file_name] = {
                    "file_path": matching_file,
                    "gist_link": gist_url,
                    "text": strip_share_token(post.content),
                }
            # else:
            # print(
            #     f"No matching file found for wikilink: [[{wikilink}]], {indexNoteName}"
            # )

    return file_info_dict


def gist_id_from_url(gist_url):
    return gist_url.rstrip("/").rsplit("/", 1)[-1]


def load_note_gists(record_path):
    if not record_path.exists():
        return {}
    return json.loads(record_path.read_text(encoding="utf-8"))


def save_note_gists(record_path, note_gists):
    record_path.parent.mkdir(parents=True, exist_ok=True)
    temporary_path = record_path.with_name(record_path.name + ".tmp")
    temporary_path.write_text(
        json.dumps(note_gists, indent=2, sort_keys=True) + "\n", encoding="utf-8"
    )
    # Anyone holding a secret Gist's ID can read it.
    temporary_path.chmod(0o600)
    temporary_path.replace(record_path)


def delete_blocked_note_gists(directory, note_gists):
    remaining_note_gists = dict(note_gists)
    for file_path in _iter_markdown_paths(directory):
        with open(file_path, "r", encoding="utf-8", errors="ignore") as file:
            raw_content = file.read()
        if not has_block_token(raw_content):
            continue

        post = frontmatter.loads(raw_content)
        gist_ids = set()
        recorded_gist_id = remaining_note_gists.pop(
            os.path.relpath(file_path, directory), None
        )
        if recorded_gist_id:
            gist_ids.add(recorded_gist_id)
        if post.metadata.get("gist_url"):
            gist_ids.add(gist_id_from_url(post.metadata["gist_url"]))
        for gist_id in sorted(gist_ids):
            delete_gist(GIST_URL_PREFIX + gist_id)

        metadata_changed = "gist_url" in post.metadata or "live" in post.metadata
        post.metadata.pop("gist_url", None)
        post.metadata.pop("live", None)
        if post.metadata and metadata_changed:
            frontmatter.dump(post, file_path)
        elif not post.metadata and (metadata_changed or raw_content.startswith("---")):
            Path(file_path).write_text(post.content, encoding="utf-8")
    return remaining_note_gists


def restore_recorded_gist_links(gist_notes, note_gists):
    # A note rewritten or recreated without its frontmatter keeps its Gist.
    linked_gist_ids = {
        gist_id_from_url(file_info["gist_link"])
        for file_info in gist_notes.values()
        if file_info["gist_link"]
    }
    for file_name, file_info in gist_notes.items():
        recorded_gist_id = note_gists.get(file_name)
        if (
            file_info["gist_link"]
            or not recorded_gist_id
            or recorded_gist_id in linked_gist_ids
        ):
            continue
        file_info["gist_link"] = GIST_URL_PREFIX + recorded_gist_id
        addGistLinkToFrontmatter(file_info["file_path"], recorded_gist_id)


def recorded_note_gists(note_gists, gist_notes):
    current_note_gists = {
        file_name: gist_id_from_url(file_info["gist_link"])
        for file_name, file_info in gist_notes.items()
        if file_info["gist_link"]
    }
    current_gist_ids = set(current_note_gists.values())
    # A renamed note carries its Gist link, so its old path must stop claiming that Gist.
    return {
        file_name: gist_id
        for file_name, gist_id in note_gists.items()
        if gist_id not in current_gist_ids
    } | current_note_gists


def setLiveFlag(allGistNotes, directory):
    gist_urls = {
        info["gist_link"] for info in allGistNotes.values() if info["gist_link"]
    }

    for file_path in _iter_markdown_paths(directory):
        fileIsGist = open(file_path).read().strip().startswith("---")
        if not fileIsGist:
            continue
        post = frontmatter.load(file_path)
        gist_url = post.metadata.get("gist_url")
        new_live_value = gist_url in gist_urls
        if gist_url:
            if post.metadata.get("live") != new_live_value:
                post.metadata["live"] = new_live_value
                frontmatter.dump(post, file_path)
        else:
            if post.metadata.get("live", None) != None:
                del post.metadata["live"]
                frontmatter.dump(post, file_path)


def process_markdown_files(directory, note_gists_path):
    note_gists = delete_blocked_note_gists(directory, load_note_gists(note_gists_path))
    indexNotes = getAllIndexNotes(directory)
    notesLinkedFromIndexNotes = getAllNotesLinkedFromIndexNotes(indexNotes, directory)
    allGistNotes = indexNotes | notesLinkedFromIndexNotes
    restore_recorded_gist_links(allGistNotes, note_gists)
    for fileName in allGistNotes:
        try:
            allGistNotes = process_single_file(fileName, allGistNotes)
        except Exception as e:
            print(
                "\n\n\n\nexception message and details: ", e, "\n", e.args, "\n\n\n\n"
            )
            traceback.print_exc()

    save_note_gists(note_gists_path, recorded_note_gists(note_gists, allGistNotes))
    setLiveFlag(allGistNotes, directory)


def wikilinksToGistLinks(md_string, allFileNames):
    # Regex pattern to match the markdown links
    pattern = r"\[\[(?P<filename>[^|\]]+)(?:\|(?P<linkText>[^]]+))?\]\]"
    note_lookup = build_note_lookup(allFileNames)

    # Function to replace matched markdown links
    def replace_func(match):
        # Extract the filename and title from the matched object
        filename = match.group("filename").split("/")[-1]  # Only take the file name
        linkText = match.group("linkText") if match.group("linkText") else filename
        linkText = linkText.replace(".md", "")
        file_info = allFileNames.get(resolve_note_link(match.group("filename"), note_lookup))
        if not file_info or "gist_link" not in file_info:
            return linkText
        else:
            fileUrl = file_info["gist_link"]

        # Return the replacement link format
        replacementLink = f"[{linkText}]({fileUrl})"
        return replacementLink

    # Use re.sub to replace the markdown links
    return re.sub(pattern, replace_func, md_string)


def addGistLinkToFrontmatter(path, gistId):
    gistLink = GIST_URL_PREFIX + gistId
    with open(path, "r") as f:
        content = f.read()
    fileObj = frontmatter.loads(content)
    fileObj.metadata["gist_url"] = gistLink
    frontmatter.dump(fileObj, path)


def process_single_file(fileName, gistFiles):
    file_info = gistFiles[fileName]
    fileText = file_info["text"]
    if not fileText:
        return gistFiles
    
    # Check if the file contains the SCRATCHPAD heading
    scratchpad_marker = "# -- SCRATCHPAD"
    
    # Split by the scratchpad marker and take only the content before it if it exists
    if scratchpad_marker in fileText:
        fileText = fileText.split(scratchpad_marker)[0].rstrip()
    else:
        # If the scratchpad marker doesn't exist, add it to the original file
        with open(file_info["file_path"], "a") as f:
            f.write(f"\n\n\n\n\n\n\n\n\n\n{scratchpad_marker}\n\n")
    
    fileText = wikilinksToGistLinks(fileText, gistFiles).replace("\n", "  \n")
    gistId = file_info["gist_link"].split("/")[-1] if file_info["gist_link"] else None
    # Create or update the gist
    gist_name = os.path.basename(fileName).replace(".md", "")
    new_gist_id = writeGist(fileText, gist_name, None, gistId).split(
        "/"
    )[-1]
    if file_info["gist_link"] is None:
        file_info["gist_link"] = GIST_URL_PREFIX + new_gist_id
        addGistLinkToFrontmatter(file_info["file_path"], new_gist_id)
    return gistFiles


def main():
    config = getConfig()
    directory_to_scan = config.get("notesFolder")
    with try_notes_repository_lock(directory_to_scan) as lock_acquired:
        if not lock_acquired:
            print("Skipping Gist sync: the notes repository is currently locked.")
            return
        create_backlinks(directory_to_scan)
        process_markdown_files(directory_to_scan, NOTE_GISTS_PATH)


if __name__ == "__main__":
    main()
