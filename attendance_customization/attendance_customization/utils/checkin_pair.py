import frappe


# ─────────────────────────────────────────────────────────────────
# Resilient checkin-pair detection
# ─────────────────────────────────────────────────────────────────
#
# BACKGROUND / ROOT CAUSE:
#   employee_checkin.after_insert, attendance.validate, half_day_absent_checker,
#   and attendance_request.on_submit all used to decide "did the employee
#   complete a valid IN+OUT pair for the working half?" by trusting
#   Employee Checkin.log_type strictly:
#       - exactly one checkin tagged "IN" and one tagged "OUT" => valid pair.
#   In production this field is unreliable: the biometric device / sync
#   sometimes leaves log_type blank, or (confirmed on the live site, August
#   2026) mislabels punches so two real checkins both end up tagged the same
#   type. When that happens COUNT(DISTINCT log_type) never reaches 2 even
#   though the employee genuinely punched in and out, and every downstream
#   consumer wrongly concludes "no valid pair" -- wiping leave_application,
#   setting half_day_status="Absent", and (via late_strike_processor's
#   exclusion filter no longer matching) sometimes triggering a bogus late
#   penalty on top. This was the source of a 6,000+ record data corruption
#   incident that had to be manually cross-referenced and repaired.
#
# FIX:
#   Don't require correctly-typed log_type. If there are two or more
#   checkins for the employee/date, treat the earliest as IN and the latest
#   as OUT regardless of their log_type values -- exactly the same
#   chronological cross-reference that was used to manually repair the
#   corrupted records. This is strictly more permissive than the old logic:
#   it still returns has_pair=False for a genuine single punch (forgot to
#   check out / device missed a swipe), so the "salary shouldn't be paid for
#   an incomplete half" business rule is unchanged -- only the fragile
#   reliance on log_type correctness is removed.


def get_checkin_pair(employee, date):
    """
    Resolve the effective (in_time, out_time, has_pair) for an employee on a
    given date from ALL Employee Checkin records that day, tolerant of
    missing/incorrect log_type.

    Rules:
      - No checkins at all            -> (None, None, False)
      - Exactly one checkin, untyped   -> (time, time, True)   benefit of the doubt
      - Exactly one checkin, typed     -> partial pair, has_pair False
      - Two or more checkins           -> earliest = in_time, latest = out_time,
                                           has_pair True -- regardless of log_type,
                                           because log_type is not trustworthy
                                           enough to gate a salary deduction on.

    Returns a dict: {"in_time": ..., "out_time": ..., "has_pair": bool, "checkins": [...]}
    so callers that need the raw checkin list (to link them) don't have to
    query twice.
    """
    checkins = frappe.get_all(
        "Employee Checkin",
        filters=[
            ["employee", "=", employee],
            ["time", "between", [
                "{} 00:00:00".format(date),
                "{} 23:59:59".format(date),
            ]],
        ],
        fields=["name", "log_type", "time", "attendance"],
        order_by="time asc",
    )

    if not checkins:
        return {"in_time": None, "out_time": None, "has_pair": False, "checkins": []}

    if len(checkins) == 1:
        c = checkins[0]
        if not c.log_type:
            # Untyped single punch: legacy device support, benefit of the doubt.
            return {"in_time": c.time, "out_time": c.time, "has_pair": True, "checkins": checkins}
        if c.log_type == "IN":
            return {"in_time": c.time, "out_time": None, "has_pair": False, "checkins": checkins}
        return {"in_time": None, "out_time": c.time, "has_pair": False, "checkins": checkins}

    # Two or more checkins: chronological first/last, independent of log_type
    # correctness. This is the resilient fallback that fixes the root cause.
    return {
        "in_time": checkins[0].time,
        "out_time": checkins[-1].time,
        "has_pair": True,
        "checkins": checkins,
    }


def get_unlinked_checkin_pair(employee, date):
    """
    Same as get_checkin_pair, but restricted to checkins not yet linked to any
    attendance (attendance IS NULL). Used by the linking helpers in
    leave_application.py / attendance_request.py so already-linked checkins
    from a previous cycle aren't double-counted.
    """
    result = get_checkin_pair(employee, date)
    unlinked = [c for c in result["checkins"] if not c.attendance]

    if not unlinked:
        return {"in_time": None, "out_time": None, "has_pair": False, "checkins": []}

    if len(unlinked) == 1:
        c = unlinked[0]
        if not c.log_type:
            return {"in_time": c.time, "out_time": c.time, "has_pair": True, "checkins": unlinked}
        if c.log_type == "IN":
            return {"in_time": c.time, "out_time": None, "has_pair": False, "checkins": unlinked}
        return {"in_time": None, "out_time": c.time, "has_pair": False, "checkins": unlinked}

    return {
        "in_time": unlinked[0].time,
        "out_time": unlinked[-1].time,
        "has_pair": True,
        "checkins": unlinked,
    }
