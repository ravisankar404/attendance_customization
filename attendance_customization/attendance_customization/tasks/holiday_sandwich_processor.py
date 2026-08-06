import frappe
from frappe.utils import add_days, getdate, nowdate


# ─────────────────────────────────────────────────────────────────
# Holiday sandwich rule
# ─────────────────────────────────────────────────────────────────
#
# BACKGROUND:
#   HRMS (via Payroll Settings' include_holidays_in_total_working_days +
#   mark_auto_attendance_on_holidays) auto-marks holidays/weekly-offs as a
#   paid day regardless of what the employee was doing on either side of
#   that holiday. Two real-world cases fall through the cracks:
#
#   CASE A -- LEAVE SANDWICH ACROSS SEPARATE APPLICATIONS
#     An employee takes Saturday as one Leave Application and Monday as a
#     SEPARATE Leave Application (rather than a single Sat-Mon application).
#     HRMS has no way to know the two applications are adjacent, so the
#     Sunday holiday in between is left as a normal auto-marked (paid)
#     "Present" day instead of being absorbed into the leave, even though
#     the employee was never actually back at work that weekend.
#
#   CASE B -- ABSENCE SANDWICH (UNAUTHORIZED ABSENCE)
#     An employee stops coming to work entirely (no checkins, no leave
#     filed at all) for an extended stretch. Every weekly-off/holiday
#     inside that stretch still gets auto-marked "Present" and paid, even
#     though the employee was not employed-in-practice around it -- there
#     is no leave, application, or attendance request of any kind
#     justifying payment for those specific holidays.
#
# FIX:
#   Daily scheduled task (mirrors half_day_absent_checker's timing/pattern).
#   For every Holiday/weekly-off date being audited, look at the nearest
#   working day immediately before and after it:
#     - Both sides covered by an APPROVED leave (same or different Leave
#       Application) -> mark the holiday's Attendance "On Leave" (Case A).
#     - Both sides "Absent" with no leave application at all -> mark the
#       holiday's Attendance "Absent" too, so payroll doesn't pay for it
#       (Case B).
#     - Anything else (employee actually worked one side, mixed
#       leave+attendance-request, etc.) -> leave untouched. This task only
#       acts on the two unambiguous sandwich cases; it never overrides a
#       genuine Present day.
#
#   Only touches holidays that are currently sitting at the default
#   "Present" (auto-marked, unpaid-consequence-free) state, so it never
#   fights with a status that was set deliberately for another reason.


def check_holiday_sandwich(date=None):
    """
    Runs daily at 6:30 AM (30 min after half_day_absent_checker) and audits
    yesterday's holiday/weekly-off dates for the sandwich cases described
    above.
    """
    yesterday = getdate(date) if date else getdate(add_days(nowdate(), -1))

    holiday_employees = _employees_with_holiday_on(yesterday)
    if not holiday_employees:
        return

    for employee, attendance_name, current_status in holiday_employees:
        try:
            _process_employee_holiday(employee, yesterday, attendance_name, current_status)
        except Exception:
            frappe.log_error(
                message=frappe.get_traceback(),
                title="holiday_sandwich_processor: failed for {} on {}".format(employee, yesterday),
            )

    frappe.db.commit()


def _employees_with_holiday_on(date):
    """
    Employees whose Attendance for `date` is currently auto-marked Present
    (the default HRMS behaviour for holidays) AND for whom `date` is an
    actual holiday on their holiday list. Returns list of
    (employee, attendance_name, status) tuples.
    """
    attendances = frappe.get_all(
        "Attendance",
        filters={
            "attendance_date": date,
            "status": "Present",
            "docstatus": 1,
        },
        fields=["name", "employee", "status"],
    )

    if not attendances:
        return []

    result = []
    for att in attendances:
        if _is_holiday_for_employee(att.employee, date):
            result.append((att.employee, att.name, att.status))
    return result


def _is_holiday_for_employee(employee, date):
    holiday_list = frappe.db.get_value("Employee", employee, "holiday_list")
    if not holiday_list:
        company = frappe.db.get_value("Employee", employee, "company")
        holiday_list = frappe.db.get_value("Company", company, "default_holiday_list")
    if not holiday_list:
        return False
    return bool(frappe.db.exists("Holiday", {"parent": holiday_list, "holiday_date": date}))


def _process_employee_holiday(employee, date, attendance_name, current_status):
    prev_day = _previous_calendar_day_status(employee, date)
    next_day = _next_calendar_day_status(employee, date)

    if prev_day is None or next_day is None:
        # No attendance record yet on one side (e.g. holiday at month
        # boundary, or the neighbouring day hasn't been processed by
        # mark_attendance yet) -- too ambiguous to act on, skip.
        return

    # ── Case A: leave sandwich (same or different Leave Application) ──────
    if prev_day["is_leave"] and next_day["is_leave"]:
        leave_ref = prev_day["leave_application"] or next_day["leave_application"]
        leave_type = prev_day["leave_type"] or next_day["leave_type"]
        frappe.db.set_value("Attendance", attendance_name, {
            "status": "On Leave",
            "leave_application": leave_ref,
            "leave_type": leave_type,
            "half_day_status": None,
        }, update_modified=False)
        frappe.logger().info(
            "holiday_sandwich_processor [{} {}]: leave-sandwiched holiday -> On Leave "
            "(linked {})".format(employee, date, leave_ref)
        )
        return

    # ── Case B: absence sandwich (unauthorized absence, no leave at all) ──
    if prev_day["is_unexplained_absent"] and next_day["is_unexplained_absent"]:
        frappe.db.set_value("Attendance", attendance_name, {
            "status": "Absent",
            "leave_application": None,
            "half_day_status": None,
        }, update_modified=False)
        frappe.logger().info(
            "holiday_sandwich_processor [{} {}]: absence-sandwiched holiday -> Absent "
            "(no leave on either side)".format(employee, date)
        )
        return

    # Mixed / worked one side / anything else -> leave the default Present as-is.


def _previous_calendar_day_status(employee, date):
    return _neighbour_status(employee, add_days(date, -1))


def _next_calendar_day_status(employee, date):
    return _neighbour_status(employee, add_days(date, 1))


def _neighbour_status(employee, date):
    att = frappe.db.get_value(
        "Attendance",
        {"employee": employee, "attendance_date": date, "docstatus": 1},
        ["status", "leave_application", "leave_type"],
        as_dict=True,
    )
    if not att:
        return None

    is_leave = att.status == "On Leave" and bool(att.leave_application)
    is_unexplained_absent = att.status == "Absent" and not att.leave_application

    return {
        "status": att.status,
        "leave_application": att.leave_application,
        "leave_type": att.leave_type,
        "is_leave": is_leave,
        "is_unexplained_absent": is_unexplained_absent,
    }
