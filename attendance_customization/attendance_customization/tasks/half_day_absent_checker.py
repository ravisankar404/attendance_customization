import frappe
from frappe.utils import add_days, getdate, nowdate

from attendance_customization.attendance_customization.utils.checkin_pair import get_checkin_pair


def check_half_day_no_show(date=None):
    """
    Runs daily at 6 AM and audits the previous day's Half Day leave attendance.

    PROBLEM:
        When an employee has an approved half-day leave, HRMS creates a submitted
        Attendance with status="Half Day" and leave_application set → shows HD/P
        in the Monthly Attendance Sheet → no salary deduction, 0.5 leave consumed.

        But if the employee ALSO doesn't come for the working half (no valid
        checkins), the system should reflect: leave for one half + absent for other.

    VALID PAIR REQUIREMENT:
        A valid attendance for the working half requires two checkins for the
        day (earliest treated as IN, latest as OUT), or a single untyped punch.

        NOTE (fixed August 2026): this used to require exactly one checkin
        typed "IN" and one typed "OUT" (COUNT(DISTINCT log_type) = 2). That was
        the actual root cause of a 6,000+ record corruption incident: the
        biometric device / sync sometimes mislabels or blanks log_type, so two
        genuine checkins could both end up tagged the same type and this task
        would wrongly conclude "no valid pair" and wipe out a correct HD/P
        record. See utils.checkin_pair.get_checkin_pair for the resilient
        chronological fallback that replaced the log_type-only check.

    FIX:
        If an employee has a Half Day leave attendance but no valid checkin
        pair for that date, we remove the leave_application link and set
        half_day_status="Absent" on the attendance record.

        Result:
          - Attendance stays "Half Day" but now shows HD/A in Monthly Sheet
            (absent/incomplete for the working half).
          - Leave Application stays approved → 0.5 leave balance consumed.
          - Payroll: 0.5 day salary deduction (for the absent working half).
          Net = L/A: leave covers one half, absent deduction for the other.

    WHY 6 AM NEXT MORNING:
        Gives the full working day (and any delayed biometric syncs) to record
        both check-in AND check-out before we declare the employee absent.

    EDGE CASE — late biometric sync after this task runs:
        employee_checkin.after_insert will restore leave_application and set
        half_day_status="Present" when a late checkin arrives — but only if
        the new checkin completes a valid pair for that date.
    """
    yesterday = getdate(date) if date else getdate(add_days(nowdate(), -1))

    # Query: all submitted Half Day attendances with leave linked for yesterday.
    attendances = frappe.get_all(
        "Attendance",
        filters=[
            ["attendance_date", "=", yesterday],
            ["status", "=", "Half Day"],
            ["docstatus", "=", 1],
            ["leave_application", "is", "set"],
        ],
        fields=["name", "employee"],
    )

    if not attendances:
        return

    no_show_att_names = []
    no_show_employees = []

    for att in attendances:
        pair = get_checkin_pair(att.employee, yesterday)
        if not pair["has_pair"]:
            no_show_att_names.append(att.name)
            no_show_employees.append(att.employee)

    if not no_show_att_names:
        return

    try:
        frappe.db.sql("""
            UPDATE `tabAttendance`
            SET leave_application = NULL, half_day_status = 'Absent', modified = NOW()
            WHERE name IN %(names)s
        """, {"names": no_show_att_names})

        frappe.logger().info(
            "half_day_absent_checker [{}]: {} employee(s) changed to HD/A "
            "(no valid checkin pair for working half): {}".format(
                yesterday, len(no_show_employees), ", ".join(no_show_employees)
            )
        )
    except Exception:
        frappe.log_error(
            message=frappe.get_traceback(),
            title="half_day_absent_checker [{}]: bulk update failed".format(yesterday),
        )
