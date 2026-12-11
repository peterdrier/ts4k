"""Nested replies and quote styles: Gmail, Apple Mail, Outlook, Exchange.

Each wrapper is a structurally different way a client quotes; each is paired
with its own slice of the scenarios so no two fixtures differ only in markup.
"""

from __future__ import annotations

from .base import Case

# (key, new reply text, quoted original, anchors in the reply, phrase only in the quote)
SCENARIOS = [
    ("budget", "Approved: the sound budget is €4,250, due 14 March 2026.",
     "Could you approve the sound rig quote from Northwind Audio?",
     ("Approved", "€4,250", "14 March 2026"), "sound rig quote"),
    ("venue", "We'll take Hall B on Saturday 18 April at 09:30.",
     "Which room should we hold for the volunteer induction?",
     ("Hall B", "18 April", "09:30"), "volunteer induction"),
    ("contract", "Signed contract is at https://docs.example.com/c/8841 — countersign by Friday.",
     "Has legal finished the redlines on the catering agreement?",
     ("https://docs.example.com/c/8841", "Friday"), "redlines"),
    ("travel", "Rosa Quint lands on flight XY482 at 22:15; Tomas picks her up.",
     "Who is collecting our guest speaker from the airport?",
     ("Rosa Quint", "XY482", "22:15", "Tomas"), "guest speaker"),
    ("refund", "Refund of $183.40 issued to order #55-9021 on 2 Feb 2026.",
     "A customer says they were charged twice for the weekend pass.",
     ("$183.40", "#55-9021", "2 Feb 2026"), "charged twice"),
    ("hire", "Decision: we hire Priya Nandakumar, start date 1 June 2026.",
     "Interview notes for both finalists are attached below.",
     ("Priya Nandakumar", "1 June 2026"), "finalists"),
    ("outage", "Root cause was an expired certificate; fixed at 03:42 UTC, ticket OPS-1187.",
     "The ticketing site is returning errors for everyone.",
     ("expired certificate", "03:42 UTC", "OPS-1187"), "returning errors"),
    ("order", "Order 300 wristbands from Lumen Print, max £610.",
     "How many wristbands do we need and from which supplier?",
     ("300 wristbands", "Lumen Print", "£610"), "which supplier"),
    ("move", "Moving the board meeting to Tuesday 7 July, dial-in https://meet.example.org/brd.",
     "I have a clash with the original board date.",
     ("Tuesday 7 July", "https://meet.example.org/brd"), "clash"),
    ("grant", "The grant of CHF 12'000 was awarded; first report due 30/09/2026.",
     "Any news from the arts foundation application?",
     ("CHF 12'000", "30/09/2026"), "arts foundation"),
    ("cancel", "Cancel the Thursday shuttle. Keep the 07:00 Sunday run, cost 95 EUR.",
     "Shuttle usage numbers are very low this week.",
     ("Thursday shuttle", "07:00 Sunday", "95 EUR"), "usage numbers"),
    ("keys", "Keys are with Okoro at gate 3 until 18:00 on 5 May.",
     "I cannot find the storage container keys anywhere.",
     ("Okoro", "gate 3", "18:00", "5 May"), "cannot find"),
]

ADDR = "Dana Field <dana@example.com>"


def _quoted(text: str, depth: int = 1) -> str:
    return "\n".join(">" * depth + " " + line for line in text.split("\n"))


def _gmail_plain(new, old):
    return (f"{new}\n\nOn Mon, Mar 2, 2026 at 9:14 AM {ADDR} wrote:\n\n"
            f"{_quoted(old)}\n>\n{_quoted('Thanks for looking into it.')}\n")


def _gmail_wrapped(new, old):
    return (f"{new}\n\nOn Tue, 3 Mar 2026 at 16:02, Dana Field of the Programming Team <\n"
            f"dana.field.programming@example.com> wrote:\n\n{_quoted(old)}\n")


def _gmail_deep(new, old):
    return (f"{new}\n\nOn Wed, Mar 4, 2026 at 8:00 AM Lee Marsh <lee@example.com> wrote:\n"
            f"> Adding Dana for context.\n>\n> On Tue, Mar 3, 2026 {ADDR} wrote:\n"
            f"{_quoted(old, 2)}\n")


def _gmail_html(new, old):
    return (f'<div dir="ltr"><div>{new}</div></div><br><div class="gmail_quote">'
            f'<div dir="ltr" class="gmail_attr">On Mon, Mar 2, 2026 at 9:14 AM Dana Field '
            f'&lt;<a href="mailto:dana@example.com">dana@example.com</a>&gt; wrote:<br></div>'
            f'<blockquote class="gmail_quote" style="margin:0 0 0 .8ex;border-left:1px #ccc solid">'
            f'<div dir="ltr"><p>{old}</p></div></blockquote></div>')


def _gmail_html_nested(new, old):
    return (f'<div dir="ltr">{new}</div><div class="gmail_quote"><div class="gmail_attr">'
            f'On Thu, Mar 5, 2026 Lee Marsh wrote:</div><blockquote>Looping in Dana.'
            f'<div class="gmail_quote"><div>On Wed, Mar 4, 2026 Dana Field wrote:</div>'
            f'<blockquote><div>{old}</div></blockquote></div></blockquote></div>')


def _apple_plain(new, old):
    return f"{new}\n\n> On 5 Mar 2026, at 10:41, {ADDR} wrote:\n> \n{_quoted(old)}\n"


def _apple_html(new, old):
    return (f'<html><head><meta http-equiv="content-type" content="text/html; charset=utf-8">'
            f'</head><body style="word-wrap: break-word;"><div>{new}</div><div><br>'
            f'<blockquote type="cite"><div>On 5 Mar 2026, at 10:41, Dana Field '
            f'&lt;dana@example.com&gt; wrote:</div><br class="Apple-interchange-newline">'
            f'<div><div>{old}</div></div></blockquote></div></body></html>')


def _apple_unquoted_attr(new, old):
    return f"{new}\n\nOn 6 Mar 2026, at 07:55, Dana Field <dana@example.com> wrote:\n\n{_quoted(old)}\n"


def _outlook_plain(new, old):
    return (f"{new}\n\nFrom: {ADDR}\nSent: Monday, March 2, 2026 9:14 AM\n"
            f"To: Sam Reed <sam@example.com>\nSubject: question\n\n{old}\n")


def _outlook_cc(new, old):
    return (f"{new}\n\n________________________________\nFrom: {ADDR}\n"
            f"Sent: 02 March 2026 09:14\nTo: Sam Reed <sam@example.com>\n"
            f"Cc: Lee Marsh <lee@example.com>\nSubject: RE: question\nImportance: High\n\n{old}\n")


def _outlook_original(new, old):
    return (f"{new}\n\n-----Original Message-----\nFrom: {ADDR}\n"
            f"Date: 2 March 2026\nSubject: question\n\n{old}\n")


def _outlook_html(new, old):
    return (f'<html><head><style>p.MsoNormal{{margin:0cm}}</style></head><body lang="EN-GB">'
            f'<div class="WordSection1"><p class="MsoNormal">{new}<o:p></o:p></p>'
            f'<div style="border:none;border-top:solid #E1E1E1 1.0pt"><p class="MsoNormal">'
            f'<b>From:</b> Dana Field &lt;dana@example.com&gt;<br><b>Sent:</b> 02 March 2026 09:14'
            f'<br><b>To:</b> Sam Reed<br><b>Cc:</b> Lee Marsh<br><b>Subject:</b> question'
            f'<o:p></o:p></p></div><p class="MsoNormal">{old}<o:p></o:p></p></div></body></html>')


def _outlook_web_html(new, old):
    return (f'<div style="font-family:Calibri">{new}</div><div id="appendonsend"></div>'
            f'<hr style="display:inline-block;width:98%"><div id="divRplyFwdMsg" dir="ltr">'
            f'<font face="Calibri"><b>From:</b> Dana Field<br><b>Sent:</b> Tuesday, 3 March 2026'
            f'<br><b>To:</b> Sam Reed<br><b>Subject:</b> question</font><div>&nbsp;</div></div>'
            f'<div><div>{old}</div></div>')


def _localized(labels, colon=":"):
    def wrap(new, old):
        frm, sent, to, subject = labels
        return (f"{new}\n\n{frm}{colon} {ADDR}\n{sent}{colon} 2026-03-02 09:14\n"
                f"{to}{colon} Sam Reed\n{subject}{colon} AW\n\n{old}\n")
    return wrap


def _attribution(line):
    def wrap(new, old):
        return f"{new}\n\n{line}\n\n{_quoted(old)}\n"
    return wrap


def _interleaved(new, old):
    return (f"On Fri, Mar 6, 2026 {ADDR} wrote:\n{_quoted(old)}\n\n{new}\n\n"
            f"> And anything else?\nNothing else from my side.\n")


def _bottom_post(new, old):
    return (f"Replying below as usual.\n\nOn 7 Mar 2026 Dana Field wrote:\n"
            f"{_quoted(old)}\n\n{new}\n")


def _disclaimer(new, old):
    return (f"{new}\n\nKind regards,\nSam Reed\nOperations Lead\n+44 20 7946 0018\n\n"
            f"CONFIDENTIALITY NOTICE: this email is intended only for the addressee. "
            f"Unauthorized use or disclosure is prohibited.\n\n"
            f"On Mon, Mar 2, 2026 {ADDR} wrote:\n{_quoted(old)}\n")


def _mobile(new, old):
    return (f"{new}\n\nSent from my iPhone\n\n> On 2 Mar 2026, at 09:14, {ADDR} wrote:\n"
            f"> \n{_quoted(old)}\n")


# name -> (builder, boilerplate that must also be dropped)
WRAPPERS = {
    "gmail_plain": (_gmail_plain, ()),
    "gmail_wrapped_attr": (_gmail_wrapped, ("wrote:",)),
    "gmail_deep": (_gmail_deep, ("for context",)),
    "gmail_html": (_gmail_html, ("<blockquote",)),
    "gmail_html_nested": (_gmail_html_nested, ("Looping in",)),
    "apple_plain": (_apple_plain, ()),
    "apple_html": (_apple_html, ("charset",)),
    "apple_unquoted_attr": (_apple_unquoted_attr, ("wrote:",)),
    "outlook_plain": (_outlook_plain, ("Sent:",)),
    "outlook_cc": (_outlook_cc, ("Sent:", "Cc:")),
    "outlook_original": (_outlook_original, ("Original Message",)),
    "outlook_html": (_outlook_html, ("Sent:", "MsoNormal")),
    "outlook_web_html": (_outlook_web_html, ("Sent:",)),
    "exchange_de": (_localized(("Von", "Gesendet", "An", "Betreff")), ("Gesendet:",)),
    "exchange_fr": (_localized(("De", "Envoyé", "À", "Objet"), " :"), ("Envoyé",)),
    "exchange_es": (_localized(("De", "Enviado", "Para", "Asunto")), ("Enviado:",)),
    "exchange_zh": (_localized(("发件人", "发送时间", "收件人", "主题"), "："), ("发送时间",)),
    "exchange_ja": (_localized(("差出人", "送信日時", "宛先", "件名")), ("送信日時",)),
    "attr_de": (_attribution("Am 02.03.2026 um 09:14 schrieb Dana Field <dana@example.com>:"),
                ("schrieb",)),
    "attr_fr": (_attribution("Le lun. 2 mars 2026 à 09:14, Dana Field <dana@example.com> a écrit :"),
                ("a écrit",)),
    "attr_es": (_attribution("El lun, 2 mar 2026 a las 9:14, Dana Field (<dana@example.com>) escribió:"),
                ("escribió",)),
    "attr_zh": (_attribution("Dana Field <dana@example.com> 于2026年3月2日周一 09:14写道："), ("写道",)),
    "attr_ja": (_attribution("2026年3月2日(月) 9:14 Dana Field <dana@example.com>:"), ("dana@",)),
    "interleaved": (_interleaved, ("wrote:",)),
    "bottom_post": (_bottom_post, ("wrote:",)),
    "disclaimer": (_disclaimer, ("CONFIDENTIALITY", "prohibited")),
    "mobile_sig": (_mobile, ("iPhone",)),
}

PER_WRAPPER = 4


def _cases() -> list[Case]:
    cases = []
    for index, (name, (build, boiler)) in enumerate(WRAPPERS.items()):
        for step in range(PER_WRAPPER):
            key, new, old, keep, quoted_only = SCENARIOS[(index + step * 3) % len(SCENARIOS)]
            cases.append(Case(
                id=f"reply-{name}-{key}",
                category="reply_html" if "html" in name else "reply_plain",
                raw=build(new, old),
                keep=keep,
                drop=(quoted_only, *boiler),
            ))
    return cases


CASES = _cases()
