"""Refresh the GitHub Releases section of both changelog files."""
import argparse
import html
import json
import re
from pathlib import Path


START = "<!-- github-releases:start -->"
END = "<!-- github-releases:end -->"
ARCHIVE_END = (1, 35, 1)
VERSION = re.compile(r"v(\d+)\.(\d+)\.(\d+)")
GENERATED_PR = re.compile(r"\s+by @[\w-]+ in https://github\.com/[\w./-]+/pull/\d+\s*$")
PACKAGES = {
    "MoodleOffline.exe": "Windows",
    "MoodleOffline-linux-x86_64": "Linux x86-64",
    "MoodleOffline-macos-arm64.zip": "macOS Apple Silicon",
    "MoodleOffline-macos-x86_64.zip": "macOS Intel",
    "MoodleOffline.apk": "Android Universal",
    "MoodleOffline-arm64-v8a.apk": "Android arm64",
    "MoodleOffline-armeabi-v7a.apk": "Android armv7",
    "MoodleOffline-x86_64.apk": "Android x86-64",
}


def published_releases(releases):
    history = []
    for release in releases:
        match = VERSION.fullmatch(release["tag_name"])
        if not match or release["draft"] or release["prerelease"] or not release["published_at"]:
            continue
        version = tuple(map(int, match.groups()))
        if version > ARCHIVE_END:
            history.append((version, release))
    return [release for _, release in sorted(history, key=lambda row: row[0], reverse=True)]


def release_summary(body):
    lines = []
    for raw in body.splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "changelog" in line.casefold():
            continue
        line = GENERATED_PR.sub("", line.lstrip("*- "))
        if line:
            lines.append(line)
    summary = " ".join(lines)
    if len(summary) > 200:
        summary = summary[:197].rstrip() + "…"
    return re.sub(r"([\\\[\]~*_`|])", r"\\\1", html.escape(summary))


def release_section(releases, repository, language):
    russian = language == "ru"
    heading = "## Релизы GitHub" if russian else "## GitHub releases"
    note = (
        "Раздел автоматически обновляется из GitHub Releases. Даты указаны по UTC. "
        "Полные заметки открываются по ссылке версии. Ниже сохранена подробная история до 1.35.1."
        if russian else
        "This section is synced from GitHub Releases. Dates are in UTC and summaries use the original language. "
        "Follow a version link for the full notes. The detailed history through 1.35.1 follows below."
    )
    columns = ("Версия", "Дата", "Что изменилось", "Пакеты с SHA-256") if russian else (
        "Version", "Date", "Summary", "Packages with SHA-256"
    )
    lines = [START, heading, "", note, "", "| " + " | ".join(columns) + " |", "| --- | --- | --- | --- |"]
    for release in releases:
        tag = release["tag_name"]
        link = f"https://github.com/{repository}/releases/tag/{tag}"
        assets = {asset["name"] for asset in release["assets"] if asset["state"] == "uploaded"}
        missing = [label for name, label in PACKAGES.items()
                   if name not in assets or name + ".sha256" not in assets]
        packages = f"{len(PACKAGES) - len(missing)}/{len(PACKAGES)}"
        if missing:
            packages += " · " + ("отсутствуют: " if russian else "missing: ") + ", ".join(missing)
        summary = release_summary(release["body"] or "") or "—"
        lines.append(f"| [{tag}]({link}) | {release['published_at'][:10]} | {summary} | {packages} |")
    return "\n".join([*lines, END])


def replace_section(text, section):
    if text.count(START) != 1 or text.count(END) != 1:
        raise ValueError("Expected exactly one pair of release history markers")
    before, _, remaining = text.partition(START)
    _, end, after = remaining.partition(END)
    if not end:
        raise ValueError("Release history markers are out of order")
    return before + section + after


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("releases", type=Path, help="JSON array from GitHub's list releases API")
    parser.add_argument("--repository", required=True, help="GitHub owner/repository")
    parser.add_argument("--root", type=Path, default=Path("."))
    args = parser.parse_args()
    if not re.fullmatch(r"[\w.-]+/[\w.-]+", args.repository):
        parser.error("--repository must be owner/repository")
    data = json.loads(args.releases.read_text(encoding="utf-8-sig"))
    if not isinstance(data, list) or not data:
        parser.error("GitHub returned no release records")
    releases = published_releases(data)
    updated = {}
    for filename, language in (("CHANGELOG.md", "ru"), ("CHANGELOG.en.md", "en")):
        path = args.root / filename
        text = path.read_text(encoding="utf-8")
        new_text = replace_section(text, release_section(releases, args.repository, language))
        if new_text != text:
            updated[path] = new_text
    for path, text in updated.items():
        path.write_text(text, encoding="utf-8", newline="\n")


if __name__ == "__main__":
    main()
