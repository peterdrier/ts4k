"""multipart/related HTML bodies with inline (cid:) images."""

from __future__ import annotations

from .base import Case


def _img(cid, alt="", extra=""):
    alt_attr = f' alt="{alt}"' if alt else ""
    return f'<img src="cid:{cid}@01DC.example" width="480" height="320"{alt_attr}{extra}>'


def _body(inner):
    return (f'<html><head><style>img{{max-width:100%}}</style></head><body>'
            f'<div style="font-family:Calibri,sans-serif;font-size:11pt">{inner}</div></body></html>')


# name -> (inner html, anchors, dropped)
_CASES = {
    "screenshot_error": ("<p>Checkout fails since 09:10:</p>" + _img("a1", "Screenshot of error 504"),
                         ("09:10", "[image: Screenshot of error 504]"), ("cid:",)),
    "floor_plan": ("<p>New layout for 18 April.</p>" + _img("b2", "Floor plan v3, exits marked"),
                   ("18 April", "[image: Floor plan v3, exits marked]"), ("cid:",)),
    "receipt_photo": ("<p>Claiming €38.20.</p>" + _img("c3", "Receipt from Hardware Depot"),
                      ("€38.20", "[image: Receipt from Hardware Depot]"), ("cid:",)),
    "two_photos": ("<p>Damage at Gate C:</p>" + _img("d4", "Bent fence panel")
                   + "<p>and</p>" + _img("d5", "Cracked light post"),
                   ("Gate C", "Bent fence panel", "Cracked light post"), ("cid:",)),
    "outlook_autoname": ("<p>Minutes attached, vote passed 7-2.</p>" + _img("e6", "image001.png"),
                         ("7-2",), ("image001", "cid:")),
    "signature_logo": ("<p>Confirmed for 5 June.</p>" + _img("f7", "logo"),
                       ("5 June",), ("logo", "cid:")),
    "no_alt": ("<p>See the map; meet at the red marker at 16:00.</p>" + _img("g8"),
               ("16:00", "red marker"), ("cid:", "[image")),
    "tracking_among_inline": (
        "<p>Poster proof, approve by 2 May.</p>" + _img("h9", "Poster proof A2")
        + '<img src="https://track.example.com/pixel.gif" width="1" height="1">',
        ("2 May", "[image: Poster proof A2]"), ("track.example.com",)),
    "image_in_table": (
        "<table><tr><th>Item</th><th>Photo</th></tr><tr><td>Banner £75</td><td>"
        + _img("i1", "Blue banner mock-up") + "</td></tr></table>",
        ("Banner £75 | [image: Blue banner mock-up]",), ("cid:",)),
    "linked_image": ('<p>Tickets live 1 Sept.</p><a href="https://tickets.example.org">'
                     + _img("j2", "Buy tickets button") + "</a>",
                     ("1 Sept", "https://tickets.example.org"), ("cid:",)),
    "reply_with_inline": (
        "<p>This one — order 40 units.</p>" + _img("k3", "Selected hi-vis vest")
        + "<blockquote><p>Which vest do you want?</p></blockquote>",
        ("40 units", "Selected hi-vis vest"), ("Which vest",)),
    "base64_inline": (
        "<p>Signature captured 11:05.</p><img alt='' width='300' height='80' "
        "src='data:image/png;base64," + "iVBORw0KGgo" * 200 + "'>",
        ("11:05",), ("base64", "iVBOR")),
}

CASES = [Case(f"inline-{name}", "inline_images", _body(inner), keep, drop)
         for name, (inner, keep, drop) in _CASES.items()]

CASES.append(Case(
    "inline-remote-banner-alt", "inline_images",
    _body('<p>News</p><img src="https://cdn.example.com/b.jpg" alt="Early-bird ends 30 April">'),
    ("30 April",),
    xfail="alt text of remote (non-cid) images is ignored by design to cut marketing noise",
))
