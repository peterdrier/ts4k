"""Broken, unclosed and hostile-to-parsers HTML. Must never crash or lose text."""

from __future__ import annotations

from .base import Case

_CASES = {
    "unclosed_tags": ("<div><p>Meet at <b>14:00 in <i>Hall B", ("14:00", "Hall B")),
    "unclosed_table": ("<table><tr><td>Deposit<td>€300<tr><td>Due<td>4 May",
                       ("Deposit", "€300", "Due", "4 May")),
    "stray_closers": ("</div></p>Payment received: $42.10</span></table>", ("$42.10",)),
    "crossed_tags": ("<b><i>Decision: ship</b> on 9 June</i>", ("Decision: ship", "9 June")),
    "unterminated_comment_before": ("<p>Gate code 4471.</p><!-- tracking", ("Gate code 4471",)),
    "unterminated_attribute": ('<p>Total €88.</p><a href="https://example.com/x>more', ("€88",)),
    "no_closing_body": ("<html><body><p>Rota published for 12-14 June.", ("12-14 June",)),
    "doubled_html": ("<html><body>Part one: 08:00.</body></html><html><body>Part two: 17:00.</body></html>",
                     ("08:00", "17:00")),
    "truncated_tag": ("<div>Flight XY482 confirmed.</div><div class=", ("XY482 confirmed",)),
    "bad_colspan": ("<table><tr><td colspan='two'>Rent</td><td>£900</td></tr>"
                    "<tr><td rowspan='-1'>Power</td><td>£120</td></tr></table>",
                    ("Rent | £900", "Power | £120")),
    "huge_span": ("<table><tr><td colspan='999999999'>Fee</td><td>€5</td></tr>"
                  "<tr><td rowspan='999999999'>Tax</td><td>€1</td></tr>"
                  "<tr><td>€2</td></tr></table>", ("Fee", "€5", "Tax", "€1", "€2")),
    "rowspan_zero": ("<table><tr><td rowspan='0'>Day 1</td><td>Build</td></tr>"
                     "<tr><td>Rehearse</td></tr></table>", ("Day 1 | Build", "| Rehearse")),
    "empty_table": ("<p>Before 10</p><table></table><table><tr></tr></table><p>After 11</p>",
                    ("Before 10", "After 11")),
    "cells_without_rows": ("<table><td>Orphan €7</td></table><p>kept 3pm</p>", ("kept 3pm",)),
    "rows_without_table": ("<tr><td>Seat 14C</td></tr><p>Row two</p>", ("Seat 14C", "Row two")),
    "deep_divs": ("<div>" * 200 + "Deep fact: 77 tickets." + "</div>" * 200, ("77 tickets",)),
    "deep_tables": ("<table><tr><td>" * 40 + "Core fact €19" + "</td></tr></table>" * 40,
                    ("Core fact €19",)),
    "null_bytes": ("<p>Ref\x00 AB-12 on 3 July</p>", ("AB-12", "3 July")),
    "cp1252_leftovers": ("<p>It’s “final” – €50</p>",
                         ("It’s “final” – €50",)),
    "entities_unterminated": ("<p>Fish &amp chips &euro 9 on Friday</p>", ("Friday", "9")),
    "mso_conditionals": ('<!--[if gte mso 9]><xml><o:OfficeDocumentSettings/></xml><![endif]-->'
                         "<div><p class=MsoNormal>Quote €1,100 valid to 8 Aug<o:p></o:p></p></div>",
                         ("€1,100", "8 Aug")),
    "style_unclosed_head": ("<head><style>p{color:red}</style></head><p>Door code 9021</p>",
                            ("Door code 9021",)),
    "script_with_markup": ("<script>document.write('<p>x</p>')</script><p>Balance £12</p>",
                           ("Balance £12",)),
    "uppercase_tags": ("<HTML><BODY><P>BRIEFING 06:45</P><BR><DIV>BAY 3</DIV></BODY></HTML>",
                       ("BRIEFING 06:45", "BAY 3")),
    "attribute_gt": ('<div data-x="a > b"><p title="1<2">Headcount 140</p></div>',
                     ("Headcount 140",)),
    "angle_bracket_address": ("Hi Peter <peter@example.com>,\nlunch is 12:30.\nBring €10.",
                              ("peter@example.com", "12:30.\nBring €10")),
    "angle_bracket_names": ("To: Bea <bea@example.org>\nCc: Lia <liam@example.org>\n\nGo at 7.\nWave 2 at 8.",
                            ("bea@example.org", "liam@example.org", "7.\nWave 2")),
    "plain_less_than": ("Keep noise <75 dB.\nCrowd >500 needs a medic.\nReview 1 Oct.",
                        ("<75 dB", ">500", "1 Oct")),
    "closing_mid_message": ("Thank you.\n\nPayment of €1,200 is due Friday 6 March.",
                            ("€1,200", "6 March")),
    "thanks_then_ps": ("Done.\n\nThanks,\nSam\n\nP.S. the new date is 4 April, not the 3rd.",
                       ("4 April",)),
    "security_alert": ("We detected unauthorized use of card 4412.\nCall +1 555 0100 today.",
                       ("4412", "+1 555 0100")),
    "legal_header": ("PRIVILEGED AND CONFIDENTIAL\nSettlement is €9,000, sign by 2 June.",
                     ("€9,000", "2 June")),
    "section_rules": ("Agenda\n---\n1. Budget €5k\n---\n2. Dates: 3-5 July and a vote on the lease.",
                      ("€5k", "3-5 July", "vote on the lease")),
    "sent_from_office": ("Update:\nSent from the Lisbon office, the contract is signed.\nStart 1 May.",
                         ("contract is signed", "1 May")),
    "markdownish_html": ("<p>1. Load in 07:00</p><p>- Soundcheck 12:00</p><p>+ Doors 18:00</p>"
                         "<p>2026. The year we moved.</p>",
                         ("1. Load in 07:00", "- Soundcheck 12:00", "+ Doors 18:00", "2026. The year")),
    "optout_plain": ("You can opt out of the Sunday shift until 9 May.\nTell Dana.",
                     ("opt out of the Sunday shift", "9 May")),
    "unsubscribe_request": ("Please unsubscribe the old vendor account 5512 before 1 June.",
                            ("account 5512", "1 June")),
}

CASES = [Case(f"broken-{name}", "broken", raw, keep) for name, (raw, keep) in _CASES.items()]
