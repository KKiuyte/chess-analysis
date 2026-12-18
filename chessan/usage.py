"""Fréquentation de l'appli, par compte (administrateur).

    .venv/bin/python -m chessan.usage              # résumé des 30 derniers jours
    .venv/bin/python -m chessan.usage 90           # ... des 90 derniers jours
    .venv/bin/python -m chessan.usage cavalierlove # détail jour par jour d'un pseudo

Sources : usage/{uid}/days/{jour} (visites, minutes actives, onglets ouverts ; écrit par l'appli
depuis le 18/12/2026) et progress/{uid} (exercices faits, avec leur date : tout l'historique).
"""
import datetime as dt
import sys
from collections import defaultdict

from google.cloud.firestore_v1.base_query import FieldFilter

from . import config, publish

ADMINS = {"rxtIlspbUSc7QPuwop2OnIFHRWF3"}       # même liste que firestore.rules
TABS = [("bilan", "Bilan"), ("exercises", "Exos"), ("games", "Parties"), ("repertoire", "Rép.")]


def gather(db, since):
    """{uid: {"pseudo", "seen", "days": {jour: fiche}}} : fiches de fréquentation et exercices par jour."""
    out = {}
    for u in db.collection("users").stream():
        d = u.to_dict()
        days = defaultdict(lambda: {"visits": 0, "minutes": 0, "tabs": {}, "ex": 0, "ok": 0})
        for f in (db.collection("usage").document(u.id).collection("days")
                  .where(filter=FieldFilter("__name__", ">=", db.collection("usage").document(u.id)
                                            .collection("days").document(since)))
                  .stream()):
            v = f.to_dict()
            days[f.id].update(visits=v.get("visits", 0), minutes=v.get("minutes", 0), tabs=v.get("tabs", {}))
        prog = db.collection("progress").document(u.id).get()
        for e in ((prog.to_dict() or {}).get("p") or {}).values() if prog.exists else []:
            t = e.get("t")
            if isinstance(t, str) and t >= since:
                days[t]["ex"] += 1
                days[t]["ok"] += e.get("s") == "ok"
        out[u.id] = {"pseudo": d.get("pseudo") or "?", "seen": d.get("seen"), "days": days}
    return out


def _when(ts):
    return ts.astimezone().strftime("%d/%m %H:%M") if ts else "—"


def summary(data, n_days):
    head = f"{'Pseudo':<16}{'Jours':>6}{'Visites':>8}{'Min.':>6}" + "".join(f"{l:>8}" for _, l in TABS) \
        + f"{'Exos faits':>12}  Dernière visite"
    print(f"Fréquentation des {n_days} derniers jours (visites, minutes et onglets : depuis le 18/12/2026)\n")
    print(head)
    print("-" * len(head))
    rows = sorted(data.items(), key=lambda kv: kv[1]["seen"] or dt.datetime.min.replace(tzinfo=dt.timezone.utc),
                  reverse=True)
    for uid, u in rows:
        days = u["days"]
        active = sum(1 for d in days.values() if d["visits"] or d["minutes"] or d["ex"])
        tot = lambda k: sum(d[k] for d in days.values())
        tabs = lambda k: sum(d["tabs"].get(k, 0) for d in days.values())
        ex, ok = tot("ex"), tot("ok")
        name = u["pseudo"] + (" (admin)" if uid in ADMINS else "")
        print(f"{name:<16}{active:>6}{tot('visits'):>8}{tot('minutes'):>6}" + "".join(f"{tabs(k):>8}" for k, _ in TABS)
              + f"{(f'{ex} ({ok} ok)' if ex else '—'):>12}  {_when(u['seen'])}")


def detail(data, pseudo):
    found = [u for u in data.values() if u["pseudo"] == pseudo]
    if not found:
        sys.exit(f"Aucun compte avec le pseudo {pseudo}")
    for u in found:
        print(f"{pseudo} — dernière visite : {_when(u['seen'])}\n")
        print(f"{'Jour':<12}{'Visites':>8}{'Min.':>6}" + "".join(f"{l:>8}" for _, l in TABS) + f"{'Exos':>6}{'ok':>4}")
        for day in sorted(u["days"]):
            d = u["days"][day]
            print(f"{day:<12}{d['visits']:>8}{d['minutes']:>6}" + "".join(f"{d['tabs'].get(k, 0):>8}" for k, _ in TABS)
                  + f"{d['ex']:>6}{d['ok']:>4}")
        if not u["days"]:
            print("(rien sur la période)")


def main(argv):
    n_days, pseudo = 30, None
    for a in argv:
        if a.isdigit():
            n_days = int(a)
        else:
            pseudo = a.lower()
    since = (dt.date.today() - dt.timedelta(days=n_days - 1)).isoformat()
    data = gather(publish.client(config.load()), since)
    detail(data, pseudo) if pseudo else summary(data, n_days)


if __name__ == "__main__":
    main(sys.argv[1:])
