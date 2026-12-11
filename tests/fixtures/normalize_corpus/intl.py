"""CJK and right-to-left text, in HTML and plain text."""

from __future__ import annotations

from .base import Case

# (key, language, greeting, fact sentence, anchors, closing, quoted-only text)
_TEXTS = [
    ("zh_invoice", "zh-CN", "您好", "发票金额为 ¥12,800，请在2026年3月20日前支付。",
     ("¥12,800", "2026年3月20日"), "谢谢", "能否发送发票"),
    ("zh_meeting", "zh-CN", "大家好", "会议改到周四下午3点，地点是第二会议室。",
     ("周四下午3点", "第二会议室"), "祝好", "原定时间是否可行"),
    ("zh_tw_ship", "zh-TW", "您好", "貨物已於4月2日寄出，追蹤編號 TW-88213。",
     ("4月2日", "TW-88213"), "敬上", "貨物寄出了嗎"),
    ("ja_confirm", "ja", "お世話になっております。", "5月10日14:00の打ち合わせを承認します。予算は30万円です。",
     ("5月10日14:00", "30万円", "承認"), "よろしくお願いいたします。", "ご都合はいかがでしょうか"),
    ("ja_deadline", "ja", "佐藤様", "締切は6月30日、提出先は https://jp.example.com/submit です。",
     ("6月30日", "https://jp.example.com/submit"), "以上です。", "締切を教えてください"),
    ("ko_booking", "ko", "안녕하세요", "예약이 확정되었습니다. 7월 8일, 금액 ₩450,000.",
     ("7월 8일", "₩450,000", "확정"), "감사합니다", "예약 가능한가요"),
    ("ar_payment", "ar", "مرحباً", "تمت الموافقة على دفع 1,500 يورو قبل 15 أبريل.",
     ("1,500", "15 أبريل", "الموافقة"), "مع التحية", "هل تمت مراجعة الطلب"),
    ("ar_venue", "ar", "السلام عليكم", "الاجتماع يوم الأحد الساعة 10:00 في القاعة B.",
     ("10:00", "الأحد", "القاعة B"), "شكراً", "أين سنلتقي"),
    ("he_decision", "he", "שלום", "החלטנו לבטל את ההופעה ב-12 ביוני. ההחזר הוא 200 ₪.",
     ("12 ביוני", "200 ₪", "לבטל"), "תודה", "מה לגבי ההופעה"),
    ("he_link", "he", "היי", "הטופס נמצא כאן: https://he.example.com/form עד יום ה׳.",
     ("https://he.example.com/form", "יום ה׳"), "בברכה", "איפה הטופס"),
    ("fa_zwnj", "fa", "سلام", "جلسه می‌شود روز ۲۰ مارس و هزینه ۵۰۰ یورو است.",
     ("می‌شود", "۲۰ مارس", "۵۰۰"), "با احترام", "زمان جلسه چیست"),
    ("mixed_bidi", "he", "Hi / שלום", "Invoice INV-3302 על סך €990 — pay by 1 July.",
     ("INV-3302", "€990", "1 July", "על סך"), "תודה", "send the invoice"),
]


def _cases():
    cases = []
    for key, lang, hello, fact, anchors, bye, quoted in _TEXTS:
        rtl = ' dir="rtl"' if lang in ("ar", "he", "fa") else ""
        cases.append(Case(
            f"intl-plain-{key}", "intl",
            f"{hello}\n\n{fact}\n\n{bye}\n\nOn Mon, Mar 2, 2026 Dana Field wrote:\n> {quoted}\n",
            anchors, (quoted,)))
        cases.append(Case(
            f"intl-html-{key}", "intl",
            f'<html lang="{lang}"><head><meta charset="utf-8"><style>body{{font-family:serif}}</style>'
            f'</head><body{rtl}><div{rtl}><p>{hello}</p><p><span style="font-size:14px">{fact}'
            f"</span></p><p>{bye}</p></div><blockquote><p>{quoted}</p></blockquote></body></html>",
            anchors, (quoted, "font-size")))
    cases += [
        Case("intl-table-zh", "intl",
             "<table><tr><th>项目</th><th>数量</th><th>金额</th></tr>"
             "<tr><td>帐篷</td><td>4</td><td>¥2,400</td></tr>"
             "<tr><td>合计</td><td colspan='2'>¥2,400</td></tr></table>",
             ("项目 | 数量 | 金额", "帐篷 | 4 | ¥2,400", "合计 | ¥2,400"), ("<td",)),
        Case("intl-table-ar", "intl",
             "<table dir='rtl'><tr><th>البند</th><th>السعر</th></tr>"
             "<tr><td>خيمة</td><td>300 يورو</td></tr><tr><td>إنارة</td><td>80 يورو</td></tr></table>",
             ("خيمة | 300 يورو", "إنارة | 80 يورو"), ("<td",)),
        Case("intl-entities", "intl",
             "<p>Caf&eacute; Z&uuml;rich &mdash; total &euro;45 &amp; tip &pound;5 "
             "&#8594; &#x65E5;&#26412;</p>",
             ("Café Zürich", "€45", "£5", "→ 日本"), ("&eacute;", "&amp;")),
        Case("intl-fullwidth", "intl",
             "<div>価格：１０，０００円（税込）　期限：８月１日</div>",
             ("１０，０００円", "８月１日"), ("<div",)),
    ]
    return cases


CASES = _cases()
