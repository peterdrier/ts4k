"""Marketing and transactional tables, including rowspan / colspan.

Anchors that span cells are written as pipe rows ("Tent | 2 | €40"), so a
table flattened into one line or with shifted columns fails.
"""

from __future__ import annotations

from .base import Case

_HEAD = ('<!DOCTYPE html><html><head><style type="text/css">.w{width:600px}'
         '@media only screen{.m{display:block}}</style></head><body bgcolor="#f4f4f4">')
_PIXEL = '<img src="https://track.example.com/o.gif?u=91" width="1" height="1" alt="">'
_FOOT = ('<table width="100%"><tr><td align="center" style="font-size:11px;color:#999">'
         '<p>You are receiving this email because you signed up on our site.</p>'
         '<p><a href="https://example.com/unsubscribe?u=91">Unsubscribe</a> | '
         '<a href="https://example.com/preferences">Update your preferences</a></p>'
         f'</td></tr></table>{_PIXEL}</body></html>')


def _shell(inner: str) -> str:
    """Typical ESP wrapper: nested layout tables around the content."""
    return (f'{_HEAD}<center><table class="w" width="600" cellpadding="0" cellspacing="0">'
            f'<tr><td style="padding:24px 24px 8px 24px"><table width="100%"><tr><td>'
            f'{inner}</td></tr></table></td></tr></table></center>{_FOOT}')


def _row(cells, tag="td", style=' style="padding:6px;border-bottom:1px solid #eee"'):
    return "<tr>" + "".join(f"<{tag}{style}>{c}</{tag}>" for c in cells) + "</tr>"


def _table(head, rows, extra=""):
    return ('<table width="100%" cellpadding="0" cellspacing="0">'
            + _row(head, "th") + "".join(_row(r) for r in rows) + extra + "</table>")


def _invoice(no, who, rows, total, due):
    body = _table(["Item", "Qty", "Price"], rows,
                  f'<tr><td colspan="2"><b>Total due</b></td><td><span>{total}</span></td></tr>')
    raw = _shell(f"<h1>Invoice {no}</h1><p>Billed to {who}. Pay by {due}.</p>{body}")
    keep = (f"Invoice {no}", who, due, f"Total due | | {total}",
            *(" | ".join(r) for r in rows))
    return raw, keep


def _schedule(day, slots, venue):
    first, *rest = slots
    rows = (f'<tr><td rowspan="{len(slots)}">{day}</td><td>{first[0]}</td><td>{first[1]}</td></tr>'
            + "".join(_row(s) for s in rest))
    raw = _shell(f"<p>Programme for {venue}</p><table>{_row(['Day', 'Time', 'Act'], 'th')}"
                 f"{rows}</table>")
    keep = (venue, f"{day} | {first[0]} | {first[1]}",
            *(f"| {t} | {a}" for t, a in rest))
    return raw, keep


def _pricing(plan_a, plan_b, price_a, price_b, deadline):
    raw = _shell(
        '<table><tr><th rowspan="2">Feature</th><th colspan="2">Plans</th></tr>'
        f"<tr><th>{plan_a}</th><th>{plan_b}</th></tr>"
        f"<tr><td>Monthly</td><td>{price_a}</td><td>{price_b}</td></tr>"
        '<tr><td>Support</td><td colspan="2">Email only</td></tr></table>'
        f"<p>Offer ends {deadline}.</p>")
    return raw, (f"| {plan_a} | {plan_b}", f"Monthly | {price_a} | {price_b}",
                 "Support | Email only", deadline)


def _linked_cells(order, items):
    rows = [(name, f'<a href="{url}">{label}</a>') for name, label, url in items]
    raw = _shell(f"<p>Order {order} has shipped.</p>{_table(['Parcel', 'Tracking'], rows)}")
    keep = (order, *(f"{name} | {label} ({url})" for name, label, url in items))
    return raw, keep


def _wrapped_cells(ref, pairs):
    rows = "".join(
        f'<tr><td><div><span style="color:#333">{k}</span></div></td>'
        f"<td><p><strong>{v}</strong></p></td></tr>" for k, v in pairs)
    raw = _shell(f"<p>Booking {ref}</p><table>{rows}</table>")
    return raw, (ref, *(f"{k} | {v}" for k, v in pairs))


def _br_cells(person, address_lines, amount):
    cell = "<br>".join(address_lines)
    raw = _shell("<table>" + _row(["Ship to", "Charged"], "th")
                 + _row([f"{person}<br>{cell}", amount]) + "</table>")
    return raw, (person, *address_lines, f"| {amount}")


def _inline_split(rows):
    """Cells whose text is split across inline tags, mid-word and mid-value."""
    body = "".join(
        f"<tr><td><span>{k[:2]}</span><span>{k[2:]}</span></td>"
        f"<td><b>{v[:1]}</b>{v[1:]}</td></tr>" for k, v in rows)
    raw = _shell(f"<table>{body}</table>")
    return raw, tuple(f"{k} | {v}" for k, v in rows)


def _digest(headline, stories, preheader_noise=True):
    noise = "&nbsp;&zwnj;" * 60 if preheader_noise else ""
    blocks = "".join(
        f'<table><tr><td><h2>{t}</h2><p>{d}</p><a href="{u}">Read more</a></td></tr></table>'
        for t, d, u in stories)
    raw = _shell(f'<div style="display:none;max-height:0">preview text {noise}</div>'
                 f"<div>{headline} {noise}</div>{blocks}")
    keep = (headline, *(x for t, d, u in stories for x in (t, d, u)))
    return raw, keep


def _footer_in_wrapper(order, amount, when):
    """Content and boilerplate share one small container."""
    raw = (f'<div><p>Order {order}: we charged {amount} on {when}.</p>'
           f"<p>You are receiving this email because you placed an order.</p></div>")
    return raw, (order, amount, when)


def _unsub_same_paragraph(plan, amount, when):
    raw = (f'<div><p>Your {plan} plan renews on {when} for {amount}. '
           f'<a href="https://example.com/unsubscribe">Unsubscribe</a></p></div>')
    return raw, (plan, amount, when)


def _opt_out_body(topic, date, name):
    """Content that merely mentions opting out / lists / settings."""
    raw = (f"<div><p>{name} says members may opt out of the {topic} by {date}.</p>"
           f"<p>Ask {name} to add you to the mailing list.</p></div>")
    return raw, (topic, date, name, "mailing list")


_BUILT = {
    "invoice_gear": _invoice("INV-2041", "Meadow Collective",
                             [("Dome tent", "2", "€480.00"), ("LED string", "10", "€95.50")],
                             "€575.50", "21 March 2026"),
    "invoice_print": _invoice("LP-77", "Sam Reed",
                              [("Posters A2", "150", "£212.00"), ("Lanyards", "300", "£189.00")],
                              "£401.00", "3 April 2026"),
    "invoice_rental": _invoice("R-9003", "Gate Crew",
                               [("Radio set", "24", "$1,320.00")], "$1,320.00", "30 May 2026"),
    "schedule_friday": _schedule("Friday", [("10:00", "Soundcheck"), ("14:00", "Doors"),
                                            ("21:30", "Fire show")], "North Field"),
    "schedule_sunday": _schedule("Sunday", [("08:00", "Teardown"), ("17:00", "Site handback")],
                                 "Quarry Stage"),
    "schedule_workshops": _schedule("12 June", [("09:15", "First aid"), ("11:00", "Radio training"),
                                                ("13:45", "Consent briefing")], "Tent 4"),
    "pricing_ticketing": _pricing("Starter", "Crew", "€19", "€49", "15 April 2026"),
    "pricing_hosting": _pricing("Basic", "Plus", "$8.50", "$22.00", "1 July 2026"),
    "tracking_cells": _linked_cells("#88-1204", [
        ("Box 1", "UPS 1Z99", "https://ship.example.com/1Z99"),
        ("Box 2", "DHL 5521", "https://ship.example.com/5521")]),
    "ticket_cells": _linked_cells("WL-310", [
        ("Adult pass", "Download", "https://tickets.example.org/a/77"),
        ("Parking", "QR code", "https://tickets.example.org/p/12")]),
    "booking_hotel": _wrapped_cells("HB-6612", [("Check-in", "4 Aug 2026"),
                                                ("Nights", "3"), ("Total", "€312.00")]),
    "booking_van": _wrapped_cells("VAN-19", [("Pickup", "07:30 Depot Road"),
                                             ("Driver", "Ines Duarte")]),
    "shipping_address": _br_cells("Lee Marsh", ["14 Harbour Lane", "Bristol BS1 6QA"], "£64.20"),
    "shipping_depot": _br_cells("Priya Nandakumar", ["Unit 7", "Freight Park", "Porto"], "€12.90"),
    "split_values": _inline_split([("Deposit", "€250"), ("Balance", "€1750")]),
    "split_dates": _inline_split([("Opens", "2026-09-01"), ("Closes", "2026-09-14")]),
    "digest_site": _digest("Site news, week 12", [
        ("Water points", "Two new taps by Gate C from 2 April.", "https://news.example.org/taps"),
        ("Volunteer cap", "Raised to 180 people.", "https://news.example.org/cap")]),
    "digest_vendor": _digest("Spring sale: 20% off until 31 March", [
        ("Generators", "From €299 this month.", "https://shop.example.com/gen"),
        ("Fencing", "Free delivery over €500.", "https://shop.example.com/fence")]),
    "digest_board": _digest("Board summary", [
        ("Decision", "The 2027 site lease was approved.", "https://intra.example.org/lease")],
        preheader_noise=False),
    "footer_wrapper_order": _footer_in_wrapper("#4471", "$59.00", "9 Jan 2026"),
    "footer_wrapper_gift": _footer_in_wrapper("G-12", "€25.00", "24 Dec 2026"),
    "renewal_domain": _unsub_same_paragraph("domain", "$14.99", "2 May 2026"),
    "renewal_storage": _unsub_same_paragraph("storage", "£6.00", "18 Oct 2026"),
    "optout_pension": _opt_out_body("pension scheme", "3 March", "Marta"),
    "optout_photo": _opt_out_body("photo consent", "10 June", "Okoro"),
}

CASES = [Case(f"table-{name}", "tables", raw, keep, ("<td", "<table", "track.example.com"))
         for name, (raw, keep) in _BUILT.items()]
