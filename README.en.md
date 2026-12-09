# Moodle Offline — download Moodle courses for offline study

[Русский](README.md) · **English**

**Moodle Offline** lets you download Moodle course materials to your computer or phone and open them without an internet connection. Search downloaded lectures, read assignments, and view a saved SevSU timetable. The app runs on Windows, Android, Linux, and macOS, with a Russian-language interface.

[Download the latest release](https://github.com/JINXPIL/Moodle-Offline/releases/latest) · [What's new](CHANGELOG.en.md)

![Moodle Offline window](docs/screenshot.png)

## What it does

- Saves lectures, slides, assignments, pages, and books by course and section. You can search and open downloaded materials offline.
- Groups copies into folders for lectures, practicals, labs, your submissions, and web pages. You can review the folders before saving, create your own, and edit or add to an existing collection.
- Shows the SevSU timetable, deadlines, grades, and electives. The **What's new** tab lists course updates.
- Can refresh downloaded courses on a timer. You can move materials and notes between devices over Wi-Fi or in a ZIP file.

## Download and get started

Open the [release page](https://github.com/JINXPIL/Moodle-Offline/releases/latest) and choose your download under **Assets**.

| Device | What to download |
| --- | --- |
| Windows | `MoodleOffline.exe`. Runs without installing Python. |
| Android | `MoodleOffline.apk`. The universal build. |
| Linux x86-64 | `MoodleOffline-linux-x86_64`. Make the file executable before running it. |
| macOS | The ZIP for your processor, if available in the release. Extract it and open `MoodleOffline.app`. |

1. Open the app and sign in to your Moodle account. The SevSU address (`https://do.sevsu.ru`) is already filled in.
2. Under **«Курсы»** (Courses), select the courses you want and click **«Скачать выбранные»** (Download selected). You can choose a download folder in Settings.
3. Once the download finishes, open the course in the app or click **«Папка курса»** (Course folder). Use **«Синхронизация»** (Sync) to fetch new files.

## Screenshots

*Examples shown with a demo course.*

### Moodle course collections

![Moodle course collection preview with lectures, practicals, labs, submitted work, and web pages](docs/moodle-course-collections.png)

### Offline search across downloaded course files

![Moodle Offline search results with matching excerpts from PDF, Word, and PowerPoint documents](docs/moodle-offline-search.png)

## Compatibility and data

You can change the Moodle address. Compatibility with other institutions depends on their Moodle version and settings. The timetable, academic record, and sports electives use SevSU services.

Materials are stored on your device. AI and notifications through external services are optional and can be enabled in Settings.

## More information

- [Version history](CHANGELOG.en.md)
- [Detailed guide to settings, running from source, and troubleshooting](https://github.com/JINXPIL/Moodle-Offline/blob/209fbdae7bcdffcc91515c3b72e3b12165594971/README.en.md) — archived from the previous README.
- [Report an issue or suggest an improvement](https://github.com/JINXPIL/Moodle-Offline/issues)
