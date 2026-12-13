# Moodle Offline by JINXPIL — Moodle course downloader for Windows and Android

[Русский](README.md) · **English**

**Moodle Offline** is an open-source Moodle course downloader for Windows, Android, Linux, and macOS. It saves lectures, assignments, and attachments so you can read and search your course files without internet access. It was built for Sevastopol State University students (SevSU, `do.sevsu.ru`) and also offers a saved timetable, notes, and scheduled sync. The interface is in Russian.

[Download Moodle Offline for Windows and Android](https://github.com/JINXPIL/Moodle-Offline/releases/latest) · [What's new](CHANGELOG.en.md)

[Quick start](#download-and-get-started) · [Moodle comparison](#how-moodle-offline-compares-with-moodle-and-the-moodle-app) · [Features](#features) · [Screenshots](#screenshots) · [Compatibility and data](#compatibility-and-data) · [FAQ](#frequently-asked-questions)

## Download and get started

Open the [release page](https://github.com/JINXPIL/Moodle-Offline/releases/latest) and choose your download under **Assets**.

| Device | What to download |
| --- | --- |
| Windows | `MoodleOffline.exe`. Runs without installing Python. |
| Android | `MoodleOffline.apk`, the universal build. If you know your device architecture, you can choose an `arm64-v8a`, `armeabi-v7a`, or `x86_64` APK instead. |
| Linux x86-64 | `MoodleOffline-linux-x86_64`. Make the file executable before running it. |
| macOS | `MoodleOffline-macos-arm64.zip` for Apple Silicon or `MoodleOffline-macos-x86_64.zip` for Intel, if available in the release. Extract it and open `MoodleOffline.app`. |

1. Open the app and sign in to your Moodle account. The SevSU address (`https://do.sevsu.ru`) is already filled in. Select **«Запомнить меня»** (Remember me) to restore your sign-in after closing the app.
2. Under **«Курсы»** (Courses), select the courses you want and click **«Скачать выбранные»** (Download selected). You can choose a download folder in Settings.
3. Once the download finishes, open the course in the app or click **«Папка курса»** (Course folder). Use **«Синхронизация»** (Sync) to fetch new files.

![Moodle Offline window](docs/screenshot.png)

## How Moodle Offline compares with Moodle and the Moodle app

**Moodle on a computer.** Moodle discontinued its standalone Moodle Desktop app for Windows, macOS, and Linux in May 2021. Moodle now recommends opening your institution's site in a web browser on a computer. SevSU students can sign in at `do.sevsu.ru`, and Moodle Offline by JINXPIL offers a separate app for downloading and reading course materials offline. [Moodle Desktop — MoodleDocs](https://docs.moodle.org/en/Moodle_Desktop)

**Moodle packages for Windows** bundle Moodle LMS with Apache, MySQL, and PHP to run a local Moodle site. They are intended for local setup and testing. Students access their enrolled SevSU courses on the university's Moodle site. [Moodle packages for Windows](https://download.moodle.org/windows/)

**Moodle in a browser** can export a ZIP containing supported resources such as files, folders, and pages. This option depends on site and course settings and the user's download permissions. [Download course content — MoodleDocs](https://docs.moodle.org/en/Download_course_content)

**The official Moodle app** can also download resources, sections, and whole courses. It lets students use supported activities offline and sync their changes when they reconnect. Offline quizzes, for example, depend on the quiz settings. [Moodle app offline features — MoodleDocs](https://docs.moodle.org/en/Moodle_app_offline_features)

**Moodle Offline by JINXPIL is a better fit when you want to work with course materials as files on your own device.**

| Task | What Moodle Offline offers |
| --- | --- |
| Gather lecture files for an exam | Group copies of lectures, practicals, labs, and your submissions into folders. The preview shows the course section, and you can edit a saved collection or add to it later. |
| Find a topic without knowing the file name | Offline search finds matching passages across courses in supported PDFs, Word documents, PowerPoint presentations, Excel spreadsheets, and saved pages. |
| Keep a local folder up to date | Sync checks files on disk and downloads new or changed materials. Choose courses, download rules, and a schedule, and optionally keep earlier versions of replaced files. |
| Move materials from a computer to a phone | Files live in the folder you choose. Transfer materials and notes over a local network or in a ZIP file. You can also save a SevSU timetable for offline use and export it to `.ics`. |

Use your university's Moodle site or the official Moodle app to submit assignments, attempt quizzes, and participate in discussions. Moodle Offline saves materials that your account has access to.

## Features

### Download and sync courses

- **Course outlines without attachments.** After sign-in, the app saves sections, descriptions, and links for your courses in the background. You can refresh an outline from the course card's **⋯** menu. Attachments download separately.
- **What it saves.** Files and folders, lecture slides, pages and books, assignment instructions and attachments, quiz descriptions and completed attempts, and IMS/SCORM materials. Access depends on your Moodle account permissions.
- **How files are organised.** Keep the course sections or group materials by activity type. Configure file names and download rules, keep older copies of replaced files, and create course archives.
- **How syncing works.** Sync checks the files on your device and downloads new or changed materials. Interrupted downloads can resume where the server supports it.
- **Download controls.** See the queue, current file, progress, speed, errors, and activity log. Pause, skip a file, or stop the job. Android system notifications show the percentage, download speed, current stage, and final result. ZIP creation and waiting for the network each have their own status.
- **Scheduled updates.** Choose when to refresh courses, the calendar, the timetable, electives, academic records, and the search index. Set intervals, retry timing, and allowed hours. Moodle Offline can alert you when Moodle comes back online.

### Connection checks and diagnostic log

- **Status indicator.** Click it to check the connection now. By default, the app checks your Moodle sign-in page and shows its response time. In **Settings → Gentle mode → Connection indicator address** (Адрес индикатора связи), enter an HTTP(S) address of your choice. **«Вернуть Moodle»** (Restore Moodle) brings back the sign-in page check. Sign-in, downloads, and scheduled updates check Moodle separately.
- **Diagnostic log.** Open **Downloads → Log → Download log** to save a text file with timestamps, download stages, and errors. The log stays in your profile across restarts. Session keys and tokens are masked when entries are written.

### Read, search, and organise materials

- **Course viewer.** Browse course sections, assignments, and attachments from one window. Scroll continuously through saved PDFs and presentations or switch to one page or slide at a time. Supported Office documents and saved web pages also open in the built-in viewer, which has a full-screen mode.
- **Files on Android.** **«Просмотр»** (Preview) uses the built-in viewer, and **«Открыть»** (Open) hands the file to an Android app that supports it. If the system file manager cannot open a folder, Moodle Offline lists its contents, highlights the selected file, and lets you copy the path.
- **Lecture packages.** Compatible lecture packages offer a table of contents and HTML or PDF export.
- **Offline search.** Search file names and text inside supported PDFs, Word documents, PowerPoint presentations, Excel spreadsheets, and saved pages. Filter by course or file type and jump to a matching passage, page, or slide where available.
- **Material collections.** Group copies into lectures, practicals, labs, submitted work, web pages, or folders of your own. Preview files, drag them between folders, or choose a destination from the list. Copied file names retain the original course section, including the teaching week when it appears in the section name. The app uses Moodle's assignment information to distinguish course attachments from files you submitted. Edit a saved collection and use **Check for new files** to add to it. The course folders keep their originals.

### SevSU study tools

| Area | What it offers |
| --- | --- |
| **Timetable** | Personal and group timetables, with day, week, month, and list views. The full-week overview supports zoom on phones. Filter by subgroup or class type, save a selected period, configure sources, print, export to `.ics`, or share a group timetable as a file. |
| **Calendar** | Classes and Moodle deadlines in one agenda, with reminders, completion marks, and `.ics` export. On phones, controls and counters wrap to fit the screen. If a refresh fails, the calendar shows saved deadlines and the time of the last successful refresh. |
| **What's new** | A feed of new or replaced files, announcements, grades, and deadline changes, with device notifications and optional Telegram or webhook delivery. |
| **Academic record** | A saved copy from the SevSU portal, with grades by semester, a grade average, and credits. |
| **Electives** | Main and backup choices, available places, allocation results, and class sign-ups where supported by the university site. |

### Notes, settings, and device transfer

- **Notes.** Keep a general notebook or add notes linked to a course. Attach photos, PDFs, or other files. Notes are stored in Markdown and included in search.
- **Multiple Moodle accounts.** Profiles keep settings, courses, and saved sign-ins separate. In **«Аккаунты Moodle»** (Moodle accounts), choose whether to remember each sign-in, check what was saved, or clear the sign-in while keeping your downloads.
- **Course organisation.** Pin, hide, or reorder courses from the **⋯** menu. Course management has separate lists for visible, pinned, and hidden courses. The hidden list identifies courses you hid and courses hidden in Moodle.
- **Interface options.** Light and dark themes, per-view settings, and control over tab order and visibility. Phones also have three- and four-column layouts, a dedicated reorder mode, and a scrollbar for long lists.
- **Transfer between devices.** Move materials and notes in a ZIP file or over a local network with a QR code. Before receiving over Wi-Fi, preview the source device, the number of files to copy, and their total size. You can also select all data except downloaded course materials. You can include selected settings, such as your group and download rules. Sign in to Moodle on the new device. Your saved password and session stay on the original device. On Android, use the system share menu to send the ZIP via Bluetooth or Quick Share where available.
- **Command-line tools.** Download and sync courses, update the search index, search files, save timetables, or monitor Moodle from a terminal.

### AI and external tools

With your own AI provider key, you can ask questions about downloaded materials, get links back to passages, summarise files, or generate practice questions. Requests send the context needed for the answer to your selected provider.

A **local MCP server** offers read-only access to selected data for compatible external tools. It is off by default.

## Screenshots

*Examples shown with a demo course.*

### Moodle course collections

![Moodle course collection preview with lectures, practicals, labs, submitted work, and web pages](docs/moodle-course-collections.png)

### Offline search across downloaded course files

![Moodle Offline search results with matching excerpts from PDF, Word, and PowerPoint documents](docs/moodle-offline-search.png)

## Frequently asked questions

### How do I download Moodle course materials to my computer?

Download `MoodleOffline.exe` on Windows, sign in to your Moodle account, select your courses, and click **«Скачать выбранные»** (Download selected). Lecture files, assignments, and attachments are saved to the folder you choose in Settings.

### Where can I download the Moodle Offline APK for Android?

Open the [latest Moodle Offline release](https://github.com/JINXPIL/Moodle-Offline/releases/latest), expand **Assets**, and select `MoodleOffline.apk`, the universal Android build.

### What can I use when Moodle is down?

After downloading a course, you can open saved lectures and course pages, search local files, and view a previously saved timetable. Sync and downloads of new materials require a connection to Moodle.

### How do I restore my Android sign-in after closing the app?

Sign in with your username and password and enable **«Запомнить меня»** (Remember me). The app protects the password with Android Keystore and can sign in again when Moodle ends the session. If you upgraded from a version that saved only the session, sign in with your password once more. Signing in with a cookie saves the current session. To remove saved sign-in data, open **«Аккаунты Moodle»** (Moodle accounts) and choose **«Очистить вход»** (Clear sign-in) next to the profile.

## Compatibility and data

You can change the Moodle address. Basic downloads on another site depend on its Moodle version, sign-in flow, and course settings. Timetables, academic records, and sports electives use SevSU services. A personal timetable or academic record update requires access to the university portal.

Downloaded files and notes are stored on your device and remain available if Moodle goes offline. AI and external notifications are enabled separately. On Android, downloads with the screen off depend on system background and network restrictions.

## More information

- [JINXPIL/Moodle-Offline source code on GitHub](https://github.com/JINXPIL/Moodle-Offline) · [MIT licence](LICENSE)
- [Version history](CHANGELOG.en.md)
- [Detailed guide to settings, running from source, and troubleshooting](https://github.com/JINXPIL/Moodle-Offline/blob/209fbdae7bcdffcc91515c3b72e3b12165594971/README.en.md) — archived from the previous README.
- [Report an issue or suggest an improvement](https://github.com/JINXPIL/Moodle-Offline/issues)
