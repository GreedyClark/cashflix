from django.utils.translation import gettext_lazy as _

SKINS = [
    ("space", _("Космос")),
    ("waves", _("Хвилі")),
    ("leaves", _("Листя")),
    ("stripes", _("Смуги")),
    ("hills", _("Гори")),
    ("breeze", _("Бриз")),
    ("dunes", _("Дюни")),
    ("petals", _("Пелюстки")),
]

BY_NAME = [
    (("чорн", "black"), "space"),
    (("біла", "білий", "white"), "waves"),
    (("приват", "privat"), "leaves"),
    (("platin", "платин"), "stripes"),
]
BY_KIND = {"cash": "breeze", "investment": "dunes"}
OTHERS = ["hills", "petals", "stripes", "space"]


def guess_skin(account):
    name = account.name.lower()
    for words, skin in BY_NAME:
        if account.kind == "card" and any(word in name for word in words):
            return skin
    return BY_KIND.get(account.kind) or OTHERS[(account.pk or 0) % len(OTHERS)]
