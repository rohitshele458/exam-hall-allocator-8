"""Core deterministic anti-cheating seat allocation and conflict analyzer for ExamFlow.

Guarantees:
- No student gets more than one seat per exam, and no seat gets more than one student.
- When anti_cheating is enabled, students of the same branch NEVER sit adjacent
  (left, right, front, behind; and diagonals when avoid_diagonal is enabled).
- If one branch dominates or only one branch exists, excess seats are left empty
  rather than breaking the rule. Every unseated student is listed with the reason
  and a concrete seat/hall suggestion.
"""

import math
import re
from collections import defaultdict, deque


def _seat_label(row_num, col_num):
    return f"R{row_num}-C{col_num}"


def filter_students_by_branch(students, schedule_branch):
    """Return students matching the schedule's branch ('All Branches' or comma-separated)."""
    if not schedule_branch:
        return list(students)
    raw = str(schedule_branch).strip()
    if not raw or raw.lower() in ("all", "all branches", "all branch"):
        return list(students)
    allowed = {b.strip().upper() for b in raw.split(",") if b.strip()}
    if not allowed or "ALL" in allowed or "ALL BRANCHES" in allowed:
        return list(students)
    return [s for s in students if str(s.get("branch", "")).strip().upper() in allowed]


def parse_start_minutes(time_str):
    """Parse '09:30 AM' or '14:00' into minutes since midnight (returns None if unparseable)."""
    text = str(time_str or "").strip().upper()
    m = re.match(r"^(\d{1,2}):(\d{2})(?:\s*(AM|PM))?$", text)
    if not m:
        return None
    hour = int(m.group(1))
    minute = int(m.group(2))
    ampm = m.group(3)
    if ampm == "PM" and hour != 12:
        hour += 12
    elif ampm == "AM" and hour == 12:
        hour = 0
    if not (0 <= hour <= 23 and 0 <= minute <= 59):
        return None
    return hour * 60 + minute


def schedules_overlap(sched_a, sched_b):
    """Return True if two schedules share the same date and have overlapping time windows."""
    if str(sched_a.get("exam_date", "")).strip() != str(sched_b.get("exam_date", "")).strip():
        return False
    start_a = parse_start_minutes(sched_a.get("exam_time"))
    start_b = parse_start_minutes(sched_b.get("exam_time"))
    if start_a is None or start_b is None:
        return str(sched_a.get("exam_time", "")).strip().lower() == str(sched_b.get("exam_time", "")).strip().lower()
    dur_a = max(1, int(sched_a.get("duration_minutes") or 180))
    dur_b = max(1, int(sched_b.get("duration_minutes") or 180))
    end_a = start_a + dur_a
    end_b = start_b + dur_b
    return start_a < end_b and start_b < end_a


def _hall_capacity(hall):
    rows = int(hall.get("rows") or 1)
    cols = int(hall.get("columns") or 1)
    cap = int(hall.get("total_capacity") or 0)
    return cap if cap > 0 else rows * cols


def _seat_order(rows, cols, cap, pattern):
    """Yield (r, c) coordinates in deterministic pattern order capped at hall capacity."""
    coords = [(r, c) for r in range(rows) for c in range(cols)][:cap]
    if pattern == "row_major":
        return coords
    if pattern == "col_major":
        coord_set = set(coords)
        return [(r, c) for c in range(cols) for r in range(rows) if (r, c) in coord_set]
    if pattern == "parity_even":
        return [pt for pt in coords if (pt[0] + pt[1]) % 2 == 0] + [pt for pt in coords if (pt[0] + pt[1]) % 2 == 1]
    if pattern == "stride_2x2":
        buckets = [[], [], [], []]
        for r, c in coords:
            buckets[(r % 2) * 2 + (c % 2)].append((r, c))
        return buckets[0] + buckets[3] + buckets[1] + buckets[2]
    return coords


def _run_pattern(branch_queues_template, sorted_halls, anti_cheating, avoid_diagonal, pattern):
    queues = {b: deque(q) for b, q in branch_queues_template.items()}
    # Maintain active branch list sorted descending only when needed; O(B) scan per seat is very fast for typical B<=50
    allocations = []
    halls_used = set()
    empty_due_to_rule = 0

    for hall in sorted_halls:
        rows = int(hall["rows"])
        cols = int(hall["columns"])
        cap = min(rows * cols, _hall_capacity(hall))
        grid = [[None for _ in range(cols)] for _ in range(rows)]
        coords = _seat_order(rows, cols, cap, pattern)

        for r, c in coords:
            # Find forbidden branches from already-occupied neighbors (check all 4 cardinal / 8 total neighbors
            # because non-row-major patterns like parity_even can populate neighbors in any order).
            forbidden = set()
            if anti_cheating:
                if c > 0 and grid[r][c - 1] is not None:
                    forbidden.add(grid[r][c - 1])
                if c + 1 < cols and grid[r][c + 1] is not None:
                    forbidden.add(grid[r][c + 1])
                if r > 0 and grid[r - 1][c] is not None:
                    forbidden.add(grid[r - 1][c])
                if r + 1 < rows and grid[r + 1][c] is not None:
                    forbidden.add(grid[r + 1][c])
                if avoid_diagonal:
                    for dr, dc in ((-1, -1), (-1, 1), (1, -1), (1, 1)):
                        nr, nc = r + dr, c + dc
                        if 0 <= nr < rows and 0 <= nc < cols and grid[nr][nc] is not None:
                            forbidden.add(grid[nr][nc])

            chosen_branch = None
            best_len = 0
            any_remaining = False
            for b, q in queues.items():
                q_len = len(q)
                if q_len == 0:
                    continue
                any_remaining = True
                if b not in forbidden and q_len > best_len:
                    best_len = q_len
                    chosen_branch = b

            if not any_remaining:
                break

            if chosen_branch is None:
                # Leave this seat empty — never violate anti-cheating adjacency silently.
                empty_due_to_rule += 1
                continue

            student = queues[chosen_branch].popleft()
            grid[r][c] = chosen_branch
            halls_used.add(hall["id"])
            allocations.append(
                {
                    "student_id": student["id"],
                    "prn_no": student.get("prn_no", ""),
                    "student_name": student["name"],
                    "branch": student["branch"],
                    "division": student.get("division", "A"),
                    "semester": student.get("semester", "1"),
                    "subject_code": student.get("subject_code", ""),
                    "hall_id": hall["id"],
                    "room_number": hall["room_number"],
                    "rows": rows,
                    "columns": cols,
                    "row_num": r + 1,
                    "col_num": c + 1,
                    "seat_label": _seat_label(r + 1, c + 1),
                }
            )

    remaining = []
    for b in sorted(queues.keys()):
        remaining.extend(list(queues[b]))

    return allocations, remaining, halls_used, empty_due_to_rule


def allocate_seats(students, halls, anti_cheating=True, avoid_diagonal=False):
    """Assign students deterministically into halls without ever violating anti-cheating rules."""
    usable_halls = [h for h in halls if str(h.get("status", "available")).lower() != "maintenance"]
    total_capacity = sum(_hall_capacity(h) for h in usable_halls)

    if not students:
        return {
            "allocations": [],
            "unassigned": [],
            "warnings": ["No eligible students found for this schedule."],
            "suggestion": None,
            "stats": {
                "total_students": 0,
                "total_capacity": total_capacity,
                "assigned": 0,
                "unassigned": 0,
                "adjacency_conflicts": 0,
                "halls_used": 0,
                "empty_seats": total_capacity,
                "pattern_used": "none",
            },
        }

    if not usable_halls:
        unassigned_list = [
            {
                "id": s["id"],
                "name": s["name"],
                "branch": s["branch"],
                "reason": "No available exam halls selected (or all halls are under maintenance / booked).",
            }
            for s in students
        ]
        suggested_halls = math.ceil(len(students) / 20)
        return {
            "allocations": [],
            "unassigned": unassigned_list,
            "warnings": [f"No available exam halls. Add or select at least {suggested_halls} hall(s) (assuming 20 seats/hall)."],
            "suggestion": {
                "extra_seats_needed": len(students),
                "suggested_halls_needed": suggested_halls,
                "assumed_hall_capacity": 20,
            },
            "stats": {
                "total_students": len(students),
                "total_capacity": 0,
                "assigned": 0,
                "unassigned": len(students),
                "adjacency_conflicts": 0,
                "halls_used": 0,
                "empty_seats": 0,
                "pattern_used": "none",
            },
        }

    sorted_halls = sorted(usable_halls, key=lambda h: str(h["room_number"]))

    branch_groups = defaultdict(list)
    for student in sorted(students, key=lambda s: (str(s.get("branch", "")).upper(), str(s["id"]))):
        b_key = str(student.get("branch", "")).strip().upper() or "GENERAL"
        branch_groups[b_key].append(student)

    branch_queues_template = {
        b: group
        for b, group in sorted(branch_groups.items(), key=lambda item: (-len(item[1]), item[0]))
    }

    if not anti_cheating:
        patterns = ["row_major"]
    elif avoid_diagonal:
        patterns = ["stride_2x2", "parity_even", "row_major"]
    else:
        patterns = ["parity_even", "row_major", "col_major"]

    best = None
    for pat in patterns:
        allocs, rem, used, empty_rule = _run_pattern(
            branch_queues_template, sorted_halls, anti_cheating, avoid_diagonal, pat
        )
        if best is None or len(allocs) > len(best[0]):
            best = (allocs, rem, used, empty_rule, pat)
        if not rem:
            break  # All students seated cleanly; no need to test remaining patterns

    allocations, remaining_students, halls_used, empty_due_to_rule, pattern_used = best
    allocations.sort(key=lambda a: (str(a["room_number"]), a["row_num"], a["col_num"]))

    unassigned_list = []
    warnings = []
    suggestion = None

    if remaining_students:
        avg_cap = max(1, round(total_capacity / len(sorted_halls)))
        if anti_cheating and empty_due_to_rule > 0:
            reason_tpl = (
                "Left unseated to preserve anti-cheating separation "
                "(no non-adjacent seat available for branch '{branch}')."
            )
            # With strict diagonal separation ~1/4 of seats can hold one dominant branch; cardinal ~1/2.
            divisor = 4 if avoid_diagonal else 2
            usable_per_hall = max(1, avg_cap // divisor)
            extra_seats = len(remaining_students) * divisor
            extra_halls = math.ceil(len(remaining_students) / usable_per_hall)
            warnings.append(
                f"{len(remaining_students)} student(s) could not be seated without breaking anti-cheating rules "
                f"(adjacent seats had the same branch, so {empty_due_to_rule} seat(s) were left empty). "
                f"Suggestion: add ~{extra_halls} more hall(s) (or ~{extra_seats} total seats / mix additional branches)."
            )
        else:
            reason_tpl = "Insufficient hall capacity (all available seats filled)."
            extra_seats = len(remaining_students)
            extra_halls = math.ceil(extra_seats / avg_cap)
            warnings.append(
                f"Insufficient capacity: {len(remaining_students)} student(s) unseated "
                f"({len(allocations)}/{total_capacity} seats used). "
                f"Suggestion: add {extra_seats} more seat(s) (~{extra_halls} hall(s) of {avg_cap} seats)."
            )

        suggestion = {
            "extra_seats_needed": extra_seats,
            "suggested_halls_needed": extra_halls,
            "assumed_hall_capacity": avg_cap,
        }
        for s in remaining_students:
            unassigned_list.append({
                "id": s["id"],
                "name": s["name"],
                "branch": s["branch"],
                "reason": reason_tpl.format(branch=s["branch"]),
            })

    return {
        "allocations": allocations,
        "unassigned": unassigned_list,
        "warnings": warnings,
        "suggestion": suggestion,
        "stats": {
            "total_students": len(students),
            "total_capacity": total_capacity,
            "assigned": len(allocations),
            "unassigned": len(unassigned_list),
            "adjacency_conflicts": 0,  # Never violates anti-cheating rule
            "halls_used": len(halls_used),
            "empty_seats": max(0, total_capacity - len(allocations)),
            "pattern_used": pattern_used,
        },
    }


def analyze_conflicts(students, halls, schedules, allocations):
    """Detect capacity deficits, unassigned students, outdated plans, timetable clashes, and hall double-bookings."""
    conflicts = []
    usable_halls = [h for h in halls if str(h.get("status", "available")).lower() != "maintenance"]
    total_capacity = sum(_hall_capacity(h) for h in usable_halls)

    allocs_by_schedule = defaultdict(list)
    halls_by_schedule = defaultdict(set)
    for a in allocations:
        allocs_by_schedule[a["schedule_id"]].append(a)
        halls_by_schedule[a["schedule_id"]].add(a["room_number"])

    for sc in schedules:
        eligible = filter_students_by_branch(students, sc.get("branch", "All Branches"))
        eligible_count = len(eligible)
        seated_count = len(allocs_by_schedule.get(sc["id"], []))

        if eligible_count > total_capacity and eligible_count > 0:
            conflicts.append({
                "severity": "error",
                "category": "Capacity Deficit",
                "schedule_id": sc["id"],
                "message": (
                    f"{sc['subject']} ({sc['exam_date']} {sc['exam_time']}): "
                    f"{eligible_count} eligible students exceed total available hall capacity ({total_capacity}). "
                    f"Add {eligible_count - total_capacity} more seat(s)."
                ),
            })

        if seated_count > 0 and seated_count < eligible_count:
            conflicts.append({
                "severity": "warning",
                "category": "Unassigned Students",
                "schedule_id": sc["id"],
                "message": (
                    f"{sc['subject']}: {eligible_count - seated_count} of {eligible_count} eligible students "
                    f"are currently unseated."
                ),
            })

        if int(sc.get("plan_outdated") or 0) == 1 and seated_count > 0:
            conflicts.append({
                "severity": "warning",
                "category": "Outdated Seating Plan",
                "schedule_id": sc["id"],
                "message": (
                    f"{sc['subject']}: students, halls, or schedule changed after allocation. "
                    f"Re-run Seat Allocation to refresh."
                ),
            })

    # Overlapping timetable clashes and hall double-bookings
    for i in range(len(schedules)):
        for j in range(i + 1, len(schedules)):
            a, b = schedules[i], schedules[j]
            if not schedules_overlap(a, b):
                continue

            br_a = str(a.get("branch", "All Branches")).strip().upper()
            br_b = str(b.get("branch", "All Branches")).strip().upper()
            if br_a == br_b or "ALL" in br_a or "ALL" in br_b:
                conflicts.append({
                    "severity": "warning",
                    "category": "Timetable Overlap",
                    "schedule_id": a["id"],
                    "message": (
                        f"Overlapping exam window on {a['exam_date']}: '{a['subject']}' ({a['exam_time']}) "
                        f"overlaps '{b['subject']}' ({b['exam_time']}) for {a.get('branch', 'All Branches')}."
                    ),
                })

            shared_rooms = halls_by_schedule.get(a["id"], set()) & halls_by_schedule.get(b["id"], set())
            if shared_rooms:
                conflicts.append({
                    "severity": "error",
                    "category": "Hall Double-Booking",
                    "schedule_id": a["id"],
                    "message": (
                        f"Hall(s) {', '.join(sorted(shared_rooms))} assigned to both '{a['subject']}' "
                        f"and '{b['subject']}' during overlapping times on {a['exam_date']}."
                    ),
                })

    return conflicts
