"""WhatsApp message bodies: plain text that must pass through essentially intact."""

from __future__ import annotations

from .base import Case

# name -> message body. Anchors are every non-blank line unless listed in _KEEP.
_BODIES = {
    "short_confirm": "yes 👍 see you 19:00",
    "amount": "sent you €45 for the pizzas 🍕",
    "address": "we're at 14 Harbour Lane, buzz 3B",
    "link": "form here https://forms.example.org/x9 pls fill by Thu",
    "bold_markers": "*IMPORTANT*: gates close at _23:00_ on Saturday",
    "multiline_list": "bring:\n- gaffer tape\n- 2x extension leads\n- the €200 float",
    "numbered": "1. load van 07:00\n2. fuel (£60 max)\n3. pickup Rosa 09:15",
    "thanks_first": "Thanks!\nand can you also grab 20 cups?",
    "thank_you_mid": "Thank you.\nThe code for the lock is 7734.",
    "cheers_mid": "cheers\nbtw rehearsal moved to 6pm Weds",
    "best_regards_forward": "Best regards,\nfrom the supplier: delivery slips to 12 May",
    "voice_note": "[voice 0:42] I'll be twenty minutes late, start without me",
    "image_caption": "[image] this is the broken pole, replacement €18",
    "location": "📍 Meeting point: https://maps.example.com/?q=51.45,-2.59",
    "contact_card": "Contact: Ines Duarte +351 912 000 111",
    "poll": "📊 Which day?\n• Fri 3 July\n• Sat 4 July",
    "forwarded_label": "Forwarded: water off 10:00-12:00 tomorrow, Block C",
    "quoting_arrow": "-> new time is 15:30\n-> same place",
    "greater_than": "capacity > 300 means we need 2 marshals",
    "emoji_only": "🔥🔥🔥",
    "rtl_mix": "מגיע ב-18:00, bring the keys 🔑",
    "cjk": "明天下午两点见，费用 ¥300",
    "dashes": "plan for sunday\n---\nbreakfast 08:00\n---\npack down 10:00, cheque for £150 to Lee",
    "underscore_rule": "___\nrota v2 below\nAna 8-12, Bo 12-4",
    "opt_out_chat": "you can opt out of the cleanup crew if you did Friday",
    "mailing": "add me to the mailing list? ines@example.org",
    "sent_from": "Sent from the road, ETA 21:10",
    "on_wrote": "On 3 May Dana wrote: the permit is approved, ref PR-55",
    "long_story": ("ok so the update from the council: permit approved, fee £230, "
                   "inspection on 9 June at 08:00, contact officer is R. Hale, "
                   "and they want the revised plan before 1 June."),
    "system_added": "Dana added Lee",
    "system_subject": "Sam changed the subject to \"Build week 2026\"",
    "edited_marker": "meet 18:45 (edited)",
}


def _cases():
    cases = []
    for name, body in _BODIES.items():
        keep = tuple(line for line in body.split("\n") if line.strip())
        cases.append(Case(f"wa-{name}", "whatsapp", body, keep))
    return cases


CASES = _cases()
