"""Forwarded messages and calendar invites (.ics text, Outlook, Gmail)."""

from __future__ import annotations

from .base import Case


def _ics(uid, summary, start, end, location, organizer, desc):
    return (
        "BEGIN:VCALENDAR\r\nVERSION:2.0\r\nPRODID:-//Example//EN\r\nMETHOD:REQUEST\r\n"
        f"BEGIN:VEVENT\r\nUID:{uid}@example.com\r\nDTSTAMP:20260301T090000Z\r\n"
        f"DTSTART:{start}\r\nDTEND:{end}\r\nSUMMARY:{summary}\r\nLOCATION:{location}\r\n"
        f"ORGANIZER;CN={organizer}:mailto:org@example.com\r\nDESCRIPTION:{desc}\r\n"
        "STATUS:CONFIRMED\r\nEND:VEVENT\r\nEND:VCALENDAR\r\n")


_EVENTS = [
    ("safety", "Safety walkthrough", "20260412T083000Z", "20260412T093000Z",
     "Main Gate", "Lee Marsh", "Bring hi-vis and the 2026 site plan."),
    ("vendor", "Vendor onboarding", "20260503T130000Z", "20260503T140000Z",
     "Room 2.14", "Dana Field", "Fee is €150 per stall."),
    ("agm", "Annual General Meeting", "20260920T170000Z", "20260920T190000Z",
     "https://meet.example.org/agm", "Marta Soler", "Quorum is 21 members."),
    ("load_in", "Stage load-in", "20260701T060000Z", "20260701T120000Z",
     "Quarry Stage", "Tomas Vey", "Truck arrives 06:15 sharp."),
]


def _ics_cases():
    cases = []
    for key, summary, start, end, location, organizer, desc in _EVENTS:
        ics = _ics(key, summary, start, end, location, organizer, desc)
        keep = (summary, start, end, location, organizer, desc)
        # A pure forward: the invite *is* the message.
        cases.append(Case(
            f"invite-forward-bare-{key}", "invites",
            f"---------- Forwarded message ----------\nFrom: {organizer} <org@example.com>\n"
            f"Date: 1 Mar 2026\nSubject: Invitation: {summary}\nTo: Sam Reed\n\n{ics}", keep))
        # The invite pasted inline under a note, no forward header.
        cases.append(Case(
            f"invite-inline-{key}", "invites",
            f"Can you make this one? Details below.\n\n{ics}", ("Can you make", *keep)))
    return cases


def _outlook_appointment(key, subject, when, where, organizer, extra):
    return Case(
        f"invite-outlook-appointment-{key}", "invites",
        f"-----Original Appointment-----\nFrom: {organizer}\nSent: 02 March 2026 11:00\n"
        f"To: Sam Reed\nSubject: {subject}\nWhen: {when}\nWhere: {where}\n\n{extra}\n",
        (subject, when, where, organizer, extra))


def _gmail_invite_html(key, title, when, where, who, link):
    raw = (
        '<div><table cellpadding="0" cellspacing="0" style="border:1px solid #ccc"><tr><td>'
        f"<h2>{title}</h2><table><tr><td>When</td><td>{when}</td></tr>"
        f"<tr><td>Where</td><td>{where}</td></tr><tr><td>Who</td><td>{who}</td></tr></table>"
        f'<p><a href="{link}">Join the meeting</a></p>'
        '<p style="font-size:11px">Invitation from <a href="https://calendar.example.com">'
        "Example Calendar</a></p></td></tr></table></div>")
    return Case(f"invite-gmail-html-{key}", "invites", raw,
                (title, f"When | {when}", f"Where | {where}", f"Who | {who}", link),
                ("<table", "border:1px"))


def _apple_forward(key, subject, when, where):
    return Case(
        f"invite-apple-forward-{key}", "invites",
        f"Begin forwarded message:\n\n> From: Dana Field <dana@example.com>\n"
        f"> Subject: {subject}\n> Date: 2 March 2026\n> To: sam@example.com\n> \n"
        f"> {subject} is on {when} in {where}.\n",
        (subject, when, where))


def _forward_with_note(key, intro, marker, body, keep):
    return Case(
        f"invite-forward-noted-{key}", "invites",
        f"{intro}\n\n{marker}\nFrom: Dana Field <dana@example.com>\n"
        f"Date: 2 March 2026\nSubject: details\n\n{body}\n", keep,
        xfail="forwarded block under a note is stripped by design "
              "(test_normalize::test_forwarded_message)")


CASES = [
    *_ics_cases(),
    _outlook_appointment("crew", "Crew briefing", "Friday 10 April 2026 18:00-19:00",
                         "Barn", "Lee Marsh", "Agenda: rota and radios."),
    _outlook_appointment("audit", "Fire audit", "Monday 11 May 2026 09:00-11:00",
                         "Site office", "Insp. Hale", "Have the 2025 certificate ready."),
    _outlook_appointment("dinner", "Volunteer dinner", "Sat 14 Nov 2026 19:30",
                         "Canteen", "Ines Duarte", "RSVP by 7 November, €12 a head."),
    _gmail_invite_html("sync", "Weekly ops sync", "Tue 3 Mar 2026 10:00 – 10:30",
                       "Room Blue", "Sam Reed, Dana Field", "https://meet.example.com/ops-sync"),
    _gmail_invite_html("press", "Press call", "Thu 4 Jun 2026 15:00 – 15:45",
                       "Online", "Marta Soler, Tomas Vey", "https://meet.example.com/press"),
    _gmail_invite_html("handover", "Gate handover", "Sun 6 Sep 2026 07:00 – 07:15",
                       "Gate A", "Okoro, Lee Marsh", "https://meet.example.com/gate"),
    _apple_forward("bbq", "Season closing BBQ", "26 September at 17:00", "the orchard"),
    _apple_forward("training", "Radio training", "8 April at 18:30", "Tent 4"),
    _forward_with_note("quote", "FYI see below.", "---------- Forwarded message ----------",
                       "The quote is €2,300, valid until 30 April.", ("€2,300", "30 April")),
    _forward_with_note("flight", "Forwarding the booking.", "-----Original Message-----",
                       "Flight XY482 departs 06:55 on 2 May.", ("XY482", "06:55", "2 May")),
]
