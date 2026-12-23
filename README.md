# ExamFlow — Exam Hall Allocator

Full-stack web application for College/University examinations (`Theory`, `Lab`, `Viva`) and Competitive/Entrance centres (`GATE`, `JEE`, `NEET`, `UPSC`, `SSC`, `CBT`, `OMR`).

## One-Command Start

```powershell
python backend/server.py
```
*(Or double-click `start_server.bat` on Windows. Configure port with `PORT=8080` and disable demo accounts with `EXAMFLOW_ENABLE_DEMO=false`.)*

Then open `http://127.0.0.1:5000/` in your browser.

## Project Files

- **Frontend (`frontend/`):**
  - `frontend/index.html` — Login/Registration screen + 7-module workspace UI
  - `frontend/styles.css` — Responsive layout & `@media print` (one-room-per-page PDF)
  - `frontend/app.js` — Client logic, One-Click Excel & Hall Allocation, import preview/mapping, and offline `localStorage` fallback
  - `frontend/xlsx.full.min.js` — Local SheetJS distribution for `.xls`/`.xlsx` support
- **Backend (`backend/`):**
  - `backend/server.py` — Python 3 stdlib REST API, RBAC enforcement, rate-limited auth, `/favicon.ico`, and static server
  - `backend/database.py` — SQLite schema (`users`, `sessions`, `students`, `halls`, `schedules`, `allocations`, `logs`) & 600,000-iteration PBKDF2 hashing
  - `backend/allocator.py` — Deterministic strict anti-cheating allocator & conflict analyzer
  - `backend/excel_utils.py` — Multi-format parser (`.xlsx`, `.xls`, `.csv`, `.tsv`, `.txt`, `.json`), preview/mapping, and formula-safe exports
- **Launcher, Samples & Tests:**
  - `start_server.bat` — Windows one-click server launcher
  - `sample_students.xlsx` / `sample_students.csv` — Sample candidate files
  - `tests/test_examflow.py` — Automated integration test suite

## Key Features
- **One-Click Hall Allocator (Excel / CSV → Seats):** Upload an Excel/CSV file (or use existing students) and allocate all available halls in a single click directly from the Dashboard or topbar.
- **Strict Anti-Cheating Engine:** Prevents adjacent same-branch seating (cardinal & optional diagonal separation), leaves excess seats empty rather than breaking rules, lists unseated students with reasons and hall suggestions, and excludes maintenance or overlapping-booked halls.
- **Role-Based Security:** Student-only self-registration (with Roll/ID approval), full management access for **Admin** and **Staff / Invigilator** roles, login role matching, failed-login rate limiting, expiring Bearer tokens, last-Admin protection, and formula-injection-safe `.xlsx` (`Seat`, `Row`, `Col`, `Student_ID`, `Student_Name`, `Branch`) / `.csv` exports.

## Demo Accounts (when `EXAMFLOW_ENABLE_DEMO=true`)
- **Admin:** `admin@examflow.edu` / `admin123`
- **Staff / Invigilator:** `staff@examflow.edu` / `staff123`
- **Student:** `student@examflow.edu` / `student123`

## Automated Tests

```powershell
python -m unittest discover -s tests -v
```
