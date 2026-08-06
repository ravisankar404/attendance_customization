import frappe
from frappe.utils import getdate

from attendance_customization.attendance_customization.utils.checkin_pair import get_checkin_pair


def after_insert(doc, method):
    """
    Fires every time an Employee Checkin record is inserted.

    PRIMARY JOB:
        When a Half Day attendance already exists (submitted), link this checkin
        to it and set in_time/out_time so mark_attendance doesn't reprocess it.

    PAIR REQUIREMENT — HD/P vs HD/A:
        Valid attendance for the working half requires a completed checkin pair
        for the day. This function keeps half_day_status in sync with the
        resulting pair state EVERY time a checkin arrives — not just the first
        time.

        NOTE (fixed August 2026): pair completeness used to be decided purely
        from doc.log_type ("IN"/"OUT"), which is unreliable in production — the
        device/sync sometimes leaves it blank or mislabels punches, which was
        the root cause of a 6,000+ record corruption incident (genuine HD/P
        records wrongly flipped to HD/A because two real checkins both came
        back tagged the same type). Pair state is now computed by
        utils.checkin_pair.get_checkin_pair(), which falls back to "earliest
        checkin = in, latest checkin = out" whenever two or more checkins
        exist for the day, regardless of log_type. in_time/out_time are still
        only written from this specific doc's log_type when it's usable, to
        avoid touching times set by legacy/manual data — but the has_pair
        decision itself no longer depends on log_type being correct.

        Two branches depending on whether leave_application is already set:

        BRANCH A — leave_application IS set on attendance:
            Sync half_day_status with the resulting pair state.
            - Now has a valid pair → half_day_status = "Present" (HD/P).
            - Pair incomplete      → half_day_status = "Absent"  (HD/A).

        BRANCH B — leave_application NOT set. Two sub-cases:
            B1) 6 AM checker removed it (biometric delay): re-link leave_application
                only when the pair is now complete.
            B2) Attendance was created from an Attendance Request (never had a
                leave_application): just set half_day_status based on pair.

    FOR PRE-LEAVE CHECKINS:
        Checkins that arrive before leave approval have no Half Day attendance yet.
        leave_application.on_update_after_submit handles that retroactively.

    EDGE CASES:
    - doc.time is None                      → return early.
    - No Half Day attendance for date       → return early (normal working day).
    """
    if not doc.time:
        return

    checkin_date = getdate(doc.time)

    attendance = frappe.db.get_value(
        "Attendance",
        {
            "employee": doc.employee,
            "attendance_date": checkin_date,
            "status": "Half Day",
            "docstatus": 1,
        },
        ["name", "in_time", "out_time", "leave_application", "half_day_status"],
        as_dict=True,
    )

    if not attendance:
        return

    update = {}

    # ── Step 1: update in_time / out_time from THIS checkin when its own
    #    log_type is usable (still respected when correct -- we're not
    #    discarding good data, just no longer trusting it exclusively). ──
    if doc.log_type == "IN" and not attendance.in_time:
        update["in_time"] = doc.time
    elif doc.log_type == "OUT" and not attendance.out_time:
        update["out_time"] = doc.time

    # ── Step 2: compute resulting pair state from ALL checkins that day,
    #    tolerant of missing/incorrect log_type (see module docstring). ──
    pair = get_checkin_pair(doc.employee, checkin_date)
    has_pair = pair["has_pair"]

    # If the resilient lookup found times we don't have on the attendance yet
    # (e.g. this doc's log_type was blank/wrong but a sibling checkin gives us
    # a usable pair), backfill them too.
    if pair["in_time"] and not (update.get("in_time") or attendance.in_time):
        update["in_time"] = pair["in_time"]
    if pair["out_time"] and not (update.get("out_time") or attendance.out_time):
        update["out_time"] = pair["out_time"]

    # ── Step 3: sync half_day_status with pair state ──────────────────────────
    if attendance.leave_application:
        # Leave is already linked. Just keep half_day_status in sync with pair.
        if has_pair and attendance.half_day_status != "Present":
            update["half_day_status"] = "Present"
        elif not has_pair and attendance.half_day_status == "Present":
            # Pair is now incomplete (e.g. only IN arrived, no OUT yet) → HD/A.
            update["half_day_status"] = "Absent"

    else:
        # leave_application is not set. Two sub-cases:
        # A) 6 AM checker removed it (biometric delay) → restore Leave Application.
        # B) Attendance was created from an Attendance Request (never had a
        #    leave_application) → just set half_day_status based on pair.
        if has_pair:
            leave = frappe.db.get_value(
                "Leave Application",
                {
                    "employee": doc.employee,
                    "half_day_date": checkin_date,
                    "half_day": 1,
                    "status": "Approved",
                    "docstatus": 1,
                },
                ["name", "leave_type"],
                as_dict=True,
            )
            if leave:
                # Sub-case A: biometric delay — restore leave_application and HD/P.
                update["leave_application"] = leave.name
                update["leave_type"] = leave.leave_type
                update["half_day_status"] = "Present"
            else:
                # Sub-case B: no Leave Application — check for Attendance Request.
                # Attendance Requests never set leave_application on attendance,
                # so the absence of leave_application is intentional here.
                att_request = frappe.db.get_value(
                    "Attendance Request",
                    {
                        "employee": doc.employee,
                        "half_day_date": checkin_date,
                        "half_day": 1,
                        "docstatus": 1,
                    },
                    "name",
                )
                if att_request:
                    update["half_day_status"] = "Present"

    # ── Step 4: persist ───────────────────────────────────────────────────────
    if update:
        frappe.db.set_value("Attendance", attendance.name, update)

    frappe.db.set_value("Employee Checkin", doc.name, "attendance", attendance.name)

    frappe.logger().info(
        "Half Day attendance {}: updated {} from Employee Checkin {}".format(
            attendance.name,
            list(update.keys()) if update else ["linked only"],
            doc.name,
        )
    )
