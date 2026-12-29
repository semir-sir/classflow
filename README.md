# ClassFlow — Regular Class and Makeup Tracking

This is an isolated first module, not a replacement for your existing project. It includes:
- teacher-only bot access (set `TEACHER_TELEGRAM_ID`);
- posts a notification to each selected section's configured Telegram group after a successful confirmation;
- choose a regular class for the configured teacher's course from their timetable;
- confirm the selected section alone, or combine A + B;
- combined confirmation checks **every timetable row** for the other section during the same time interval;
- duplicate-confirmation protection for the same session on the same real local calendar date;
- confirms only before a class starts in the configured local timezone; an unconfirmed class selected after it ends becomes a makeup obligation and the next weekly occurrence is offered;
- persistent SQLite storage;
- transactional credit deductions, one duration deduction per confirmed section;
- prevents confirmation if a section has insufficient credit hours.

## Makeup Class Tracking
The teacher can select **Cancel Regular Class** from `/start` to cancel an upcoming occurrence of their configured course from their timetable, whether or not it was confirmed first. The menu excludes elapsed classes and occurrences already cancelled. It creates one persistent makeup obligation for the timetable date and immediately sends a cancellation notice to the affected section's configured group. Cancelling does not alter credit-hour balances. Repeating a cancellation action returns the existing obligation instead of creating a second record or sending another notice. Legacy confirmations with mismatched dates are preserved and are not treated as timetable occurrences.

Use **Makeup Obligations** or `/makeups` to review all Pending and Planned obligations. Choose **Plan a makeup**, select one of the next four calendar days, then choose a 1.0–3.0 hour duration in half-hour steps. Class suggestions avoid every timetable entry for the affected section(s), existing planned makeup classes, and the 06:30–07:30 local lunch window. On selection, the plan is saved and the selected duration is deducted once from each affected section's credit balance. The bot broadcasts to the affected teacher-linked section groups. Completed and No Makeup Required remain available for updating obligations.

Each cancelled occurrence is one obligation row. When both sections attended the same occurrence, the row records `A,B` and the teaching duration once. Scheduling a makeup deducts the selected duration from each affected section; cancellation and status-only updates do not change balances. Makeup schedules and their selected duration persist across restarts.

The next-day reminder date is the calendar day after the original class date in the stored confirmation. A background task checks due obligations immediately on bot startup and then every 60 seconds, using `TIMEZONE`; reminders missed while the bot is stopped are delivered after restart. A reminder is claimed in SQLite before sending, so it is attempted at most once and cannot be duplicated by a restart. If Telegram rejects the private message because the teacher has not started a private chat, the obligation remains visible with a delivery note. After the teacher opens the bot privately and sends `/start`, that specifically rejected reminder is retried. Telegram can require this private `/start` before the bot is permitted to send reminders. Unattempted cancellation group notices also remain queued in SQLite and are picked up by the background task after a restart.

Group and private notifications are mocked in the tests. No test sends a real Telegram message.

## Credit analysis
The teacher can select **Credit Check**, then Section A or Section B. The report compares the section's remaining balance with the 64.0-hour baseline, displays hours used and remaining, both percentages, a 20-cell used-hours bar, and active sessions logged. Active sessions count confirmed regular occurrences not recorded as cancelled plus makeup obligations marked Planned with a scheduled time or Completed. The calculation reads the existing SQLite balances and records; it does not change them.

## My Catalogue and Track Progress
The main menu has two separate lesson tools. **My Catalogue** manages courses, chapters, documents, and topic lists. **Track Progress** starts by choosing Section A or B, then shows each chapter's current coverage and overall coverage using confirmed topic counts. Teachers can record the last topic covered or mark one or several chapters complete. Teaching dates use the only matching confirmed lesson when there is one, ask the teacher to choose when several match, and use the local current date when no matching session exists. Every update is saved to a read-only Teaching History.

A complete text-based PDF, DOCX, or PPTX syllabus can be imported and reviewed before confirmation. Alternatively, create a course manually, add chapters, add or rename topics, and attach any Telegram document type to each course chapter. Existing files from the earlier Chapter Management screen can be linked without uploading them again. Each workspace receives ten default Chapter 1–10 entries, shown five per page; extra chapters can be added. Course chapters, topic names, and attachment references are stored persistently in SQLite.

From an upcoming confirmed class, choose **Prepare Lesson** and select topics, or choose **Plan Entire Chapter**. ClassFlow remembers the selected course for later occurrences of that same scheduled course. Per-class lesson planning remains available under **Track Progress → Upcoming & Recent Lessons**. Cumulative section progress is separate from the topics planned for one class.

PDF, DOCX, and PPTX parsing happens locally; no OCR or external AI service is used. Text in PowerPoint slide shapes is extracted, but text embedded only in slide images cannot be read. Scanned/image-only PDFs are reported as unreadable until OCR is added in a future feature. The default upload limit is 10 MB and can be changed with `SYLLABUS_MAX_UPLOAD_MB` (1–19 MB, kept below Telegram's current 20 MB bot-download limit). Install the project dependencies with `python -m pip install -r requirements.txt`, then restart the existing bot with `python bot.py`.

### Existing Chapter Management files

Files attached before the course workflow remain in their existing SQLite records. Open **Courses & Lessons → course → chapter → Use a Previously Uploaded File** to link one of those files to the chapter. Linking copies its Telegram file reference and metadata; it leaves the original attachment intact. The earlier Chapter Management screen remains reachable from Courses & Lessons for reviewing those stored files.

The SQLite update is additive: it adds per-course-chapter material metadata, a course-to-syllabus default link, cumulative per-section chapter progress, and read-only teaching history. Existing course outlines, topic assignments, class confirmations, balances, and stored Chapter Management attachments are preserved. Removing a course chapter's material clears only its Telegram file reference; it does not delete topics or progress.

## Multiple teacher workspaces
Each teacher is recognized by `effective_user.id`. The matching profile supplies the teacher's name, course, timetable, timezone, and credit-hour starting pool. Section group destinations are stored only in that teacher's isolated SQLite workspace. `/start` opens a personalized dashboard with that teacher's name, course, remaining credits, confirmed-session counts, and Section A/B group-link actions. New users can apply with `/register`; unapproved users cannot access teacher handlers or group notification actions.

Existing teachers can remain code-configured with `TEACHER_TELEGRAM_ID` or entries in `data/teacher_profiles.json`; use the six ready-to-fill examples there as a guide. Each profile can point to its own verified timetable; the default template points to the current timetable. The `course_name` should match the course title in that timetable; it is used for the dashboard and regular-class confirmation/cancellation menu. `credit_hours` sets each section's initial pool. Existing balances are never reset on restart. All teachers, including configured teachers, must link their own section groups from the dashboard before notifications or credit-changing class actions can proceed.

Every teacher gets a separate `data/teachers/<telegram-id>.sqlite3` database. Confirmations, balances, cancellations, makeup plans, linked groups, course catalogues, materials, and teaching history stay inside that teacher's database. Code-configured IDs are approved when first seeded. The central `data/teacher_registry.sqlite3` stores registration requests, one-time group-link codes, and admin decisions separately from all teaching workspaces. The tracked profile registry contains teacher names, Telegram user IDs, course names, credit hours, and timetable settings. The bot token stays in the ignored `.env` file or hosting panel environment settings; it is never stored in the profile registry. Both SQLite databases are excluded from Git.

## Teacher registration and admin approval
Users start in a private bot chat and choose **Register as a Teacher** (or send `/register`). The bot first asks for `TEACHER_INVITE_CODE`; only a correct code opens the form. Invalid or missing codes do not create database records or admin alerts. The bot then collects name, course name, phone number, and separate Section A and B starting credit-hour balances. The request and phone number are stored as `pending` in `data/teacher_registry.sqlite3`; the bot privately sends the details and Approve/Reject buttons to `ADMIN_TELEGRAM_ID`. Until approval, that Telegram ID cannot use teacher commands, class confirmation, lesson tools, or group notifications. Approving creates that teacher's isolated SQLite workspace and enables their dashboard. Rejected users can submit again; suspended users remain blocked.

Only the numeric ID in `ADMIN_TELEGRAM_ID` can use `/admin` or its approval buttons. The fallback is `7408590806`; configure the same value in the host's environment if the host does not load the project's local `.env`. The admin dashboard shows pending and approved teachers and provides one-tap approval, rejection, and suspension. The admin must start a private chat with the bot before Telegram can deliver registration alerts or teacher approval notices.

## One-time section group linking
After approval, the teacher opens `/start` privately and taps **Link Section A Group** or **Link Section B Group**. ClassFlow returns a 24-hour, single-use Telegram `startgroup` link. The teacher forwards that message to the matching class representative. The representative opens it, chooses the correct group, and adds ClassFlow. ClassFlow stores the numeric group ID and title in that teacher's own workspace, consumes the link, checks whether it can send messages, and confirms the link privately to the teacher. A link can be replaced from the dashboard; **Unlink** removes the current destination. No shared group ID or fallback is used. Confirmation, cancellation, and makeup notifications go only to the linked groups for the selected sections. If a needed section is unlinked, the bot blocks the action before saving it or deducting credits and prompts the teacher to link that group.

## Database migration
At startup, `init_db()` creates the makeup tables if absent. For databases with the earlier confirmed-only schema, it rebuilds the two makeup tables to make `confirmation_id` optional and adds a unique `(session_id, original_date)` key. Existing obligations and group notification state are copied; confirmations and balances are preserved. The occurrence key prevents duplicate cancellation records even when no confirmation exists.

## Timetable and local time
The existing teacher's `data/timetable.json` contains all 24 entries for Sections A and B from the updated 2nd Year Semester I schedule dated October 25, 2026. Each additional teacher points to their own verified timetable in their profile. Displayed times in the existing schedule are converted to Ethiopian local clock time by subtracting six hours (08:30 becomes 02:30, 13:30 becomes 07:30). Each workspace uses its configured timezone for dates and local-time handling.

The starting balance is 64 hours per section, inserted only on first database initialization. Existing saved balances are not overwritten on restart; adjustments to a running database must be applied separately.

## Run
1. Install Python 3.10 or newer.
2. From the project folder, create a virtual environment (recommended): `py -m venv .venv`.
3. Install dependencies: `.venv\\Scripts\\python.exe -m pip install -r requirements.txt`.
4. Copy `.env.example` to `.env`: `Copy-Item .env.example .env`.
5. Set `BOT_TOKEN` and the current teacher's numeric Telegram ID. Set `TEACHER_NAME` and `TEACHER_COURSE_NAME`; keep `.env` private.
6. Set a private `TEACHER_INVITE_CODE` and `ADMIN_TELEGRAM_ID`. Fill any pre-approved teacher entries in `data/teacher_profiles.json` with their details; new teachers can self-register and wait for approval. Point `schedule` at a teacher-specific timetable when needed. Each approved teacher links both section groups from their dashboard using a one-time link. Grant ClassFlow permission to send messages in each group.
7. From the project folder, run `.venv\\Scripts\\python.exe bot.py` (Pterodactyl/Linux: `python bot.py`). `app.py` is also supported. On Pterodactyl, configure `BOT_TOKEN` in the server environment or upload a private `.env`; never put it in the startup command or GitHub. Keep teacher profile files, timetable files, and SQLite databases in persistent server storage.
8. Run the test suite with `.venv\\Scripts\\python.exe -m unittest discover -s tests -v`.

In Telegram, send `/start` to the bot.
Before confirming, the bot checks it can access all selected sections' linked groups; if any is unlinked or inaccessible, no confirmation or credit deduction is made. A combined confirmation is sent once to each distinct selected section group.

## Timetable conflict checks
- In the existing teacher's timetable, Section A's Monday System Analysis and Design overlaps Section B's Introduction to Information Systems and Society.
- Section A's Friday System Analysis and Design overlaps Section B's Introduction to Information Systems and Society.
- Section B's Tuesday System Analysis and Design overlaps Section A's Basic Computer Programming II.
- Section B's Thursday System Analysis and Design overlaps Section A's Introduction to Management.
- Therefore, the current timetable blocks combining A+B for each listed regular System Analysis and Design session.

## Scope decisions for this module
- A successful confirmation sends a message to each distinct selected section group. A Telegram send failure does not undo a confirmation or credit deduction already saved in SQLite.
- Regular class cancellation is available for upcoming timetable occurrences whether or not they have a confirmation; it does not reverse or deduct credit hours.
- The credit deduction is based on the selected regular class duration and is applied to each section included in the confirmation.
- The confirmation is recorded against the date in `TIMEZONE`; the database prevents confirming the same timetable session twice on that date. This allows the same weekly session to be confirmed on later calendar dates.
