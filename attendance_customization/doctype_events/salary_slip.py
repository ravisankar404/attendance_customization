import frappe


# ─────────────────────────────────────────────────────────────────
# Payroll-side permanent fixes
# ─────────────────────────────────────────────────────────────────
#
# BACKGROUND:
#   These two corrections were originally deployed as an ad-hoc Server
#   Script directly on the live site (2026-08-01/02, iterated through
#   2026-08-04) while diagnosing why payroll figures didn't match SVCE's
#   manual calculations. Moving them into the app proper so they're
#   version-controlled and don't depend on a hand-maintained Server Script
#   surviving a site migration.
#
#   Both corrections were built, broken, and re-verified against SVCE's
#   independent manual payroll figures before landing here -- see the
#   inline notes on each for what NOT to do (two earlier versions of this
#   logic were wrong and had to be reverted).


def before_save(doc, method):
    if not (doc.employee and doc.start_date and doc.end_date):
        return

    changed = False
    changed = _deduct_unexplained_half_days(doc) or changed

    if changed:
        # calculate_net_pay() re-prices every component with
        # depends_on_payment_days against the CURRENT doc.payment_days /
        # doc.total_working_days -- it does not recompute those fields
        # itself, so this is safe to call after adjusting them above.
        doc.calculate_net_pay()


def _deduct_unexplained_half_days(doc):
    """
    Deduct 0.5 payment day for every genuinely unexplained Half Day
    attendance in the payroll period -- i.e. status='Half Day' with no
    Leave Application linked.

    IMPORTANT -- do NOT exclude Attendance Request-covered half days here.
    An earlier version of this logic exempted half days covered by an
    approved half-day Attendance Request (reasoning: "permission excuses
    the absence, just like leave"). That was wrong. Confirmed against
    SVCE's manual payroll figures on 2026-08-04: an approved half-day
    Attendance Request excuses the absence from being treated as
    misconduct, but does NOT exempt it from the 0.5 day pay deduction the
    way an approved Leave Application does. Keerthi M (HR-EMP-00166) and
    Surya Kumari S (HR-EMP-00424) were the cases that proved this -- both
    had an Attendance Request covering their missing half, and SVCE's
    manual figure still deducted 0.5 day for both.
    """
    unexplained_half_days = frappe.db.sql("""
        SELECT COUNT(*) FROM `tabAttendance` a
        WHERE a.employee = %s
        AND a.attendance_date BETWEEN %s AND %s
        AND a.status = 'Half Day'
        AND (a.leave_application IS NULL OR a.leave_application = '')
                -- A Half Day whose other half is Absent (late-penalty Half
        -- Days, no-show Half Days) is already deducted 0.5 day by Frappe's
        -- native calculation. Deducting here too made it 1.0 day (Nov 2026).
        AND (a.half_day_status IS NULL OR a.half_day_status != 'Absent')
        AND a.docstatus = 1
    """, (doc.employee, doc.start_date, doc.end_date))[0][0]

    if not unexplained_half_days:
        return False

    deduction = unexplained_half_days * 0.5
    doc.payment_days = (doc.payment_days or 0) - deduction
    doc.absent_days = (doc.absent_days or 0) + deduction
    return True


# ─────────────────────────────────────────────────────────────────
# DELIBERATELY NOT IMPLEMENTED -- pro-rating total_working_days
# ─────────────────────────────────────────────────────────────────
#
# An earlier version of this hook also shrank doc.total_working_days to
# match a mid-period joiner/leaver's actual employed span (e.g. 9 days for
# someone who joined the 22nd of a 31-day month), reasoning that paying
# them 9/9 of the pro-rated numerator made sense.
#
# CONFIRMED WRONG on 2026-08-04 against SVCE's manual payroll figures for
# nine mid-period joiners/leavers (HR-EMP-00322, 01581, 01791-01795, 01797,
# 01798). SVCE's convention -- and the correct one -- is:
#
#     pay = monthly_component_amount * (payment_days / FULL_period_days)
#
# i.e. total_working_days should stay the full calendar period length.
# Shrinking it to the employed span made the ratio artificially close to
# 1.0, paying partial-month joiners/leavers their FULL monthly rate for a
# partial month. Every one of the nine cases matched SVCE's manual figure
# exactly once this was reverted to leave total_working_days untouched. Do
# not reintroduce that pro-ration.
