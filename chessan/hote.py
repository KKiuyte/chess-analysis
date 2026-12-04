"""Serveur coordinateur « maison » : prend les analyses que la Cloud Function lui confie.

    CHESSAN_HOST=maison GOOGLE_APPLICATION_CREDENTIALS=secrets/analyse-job.json \\
        .venv/bin/python -m chessan.hote

(service systemd : deploy/chessan-hote.service).

- Signe de vie : workers/<hôte> {seen, busy} écrit toutes les 30 s. La fonction lancerAnalyse
  (functions/index.js) confie une demande à l'hôte s'il a donné signe de vie depuis moins de 90 s
  (et, pour une demande d'un joueur, s'il n'est pas déjà occupé) : requests/{pseudo} passe à
  « queued » avec runner = <hôte>. Sinon elle lance Cloud Run, comme avant.
- Prise en charge : transaction queued → running (une demande n'est jamais faite deux fois : la
  fonction secoursAnalyse la reprend pour Cloud Run si l'hôte ne l'a pas prise à temps).
- Une analyse à la fois, dans un processus à part (python -m chessan.worker <pseudo>), 3 h au plus
  comme le job Cloud Run.
"""
import os
import queue
import subprocess
import sys
import threading
import time
import traceback

from . import config, publish

HOST = os.environ.get("CHESSAN_HOST") or sys.exit("CHESSAN_HOST manquant (nom de l'hôte, ex. maison)")
if not os.environ.get("CHESSAN_WORKDIR"):
    sys.exit("CHESSAN_WORKDIR manquant (dossier de travail, vidé pour chaque joueur analysé)")
HEARTBEAT = 30          # s entre deux signes de vie
POLL = 60               # s entre deux relectures de la file (filet de sécurité de l'écoute en direct)
TIMEOUT = 3 * 3600      # durée max d'une analyse, comme le job Cloud Run

todo = queue.Queue()
busy = {"pseudo": None}


def main():
    from firebase_admin import firestore
    from google.cloud.firestore_v1.base_query import FieldFilter

    db = publish.client(config.load())
    me = db.collection("workers").document(HOST)
    pending = (db.collection("requests")
               .where(filter=FieldFilter("runner", "==", HOST))
               .where(filter=FieldFilter("status", "==", "queued")))

    def beat():
        me.set({"seen": firestore.SERVER_TIMESTAMP, "busy": busy["pseudo"]}, merge=True)

    def heartbeat():
        while True:
            try:
                beat()
            except Exception:
                traceback.print_exc()
            time.sleep(HEARTBEAT)

    def on_snapshot(docs, changes, read_time):
        for d in docs:
            todo.put(d.id)

    def poll():
        while True:
            try:
                for d in pending.stream():
                    todo.put(d.id)
            except Exception:
                traceback.print_exc()
            time.sleep(POLL)

    @firestore.transactional
    def claim(tx, ref):
        r = ref.get(transaction=tx).to_dict() or {}
        if r.get("status") != "queued" or r.get("runner") != HOST:
            return False
        tx.update(ref, {"status": "running", "step": "Démarrage de l'analyse",
                        "updatedAt": firestore.SERVER_TIMESTAMP})
        return True

    # Analyse interrompue par un arrêt du service ou du serveur : le joueur peut réessayer tout de suite.
    for d in (db.collection("requests").where(filter=FieldFilter("runner", "==", HOST))
              .where(filter=FieldFilter("status", "==", "running")).stream()):
        print(f"Analyse de {d.id} interrompue : marquée en erreur", flush=True)
        d.reference.update({"status": "error", "error": "L'analyse a été interrompue. Réessaie.", "step": None,
                            "finished": firestore.SERVER_TIMESTAMP, "updatedAt": firestore.SERVER_TIMESTAMP})

    threading.Thread(target=heartbeat, daemon=True).start()
    threading.Thread(target=poll, daemon=True).start()
    pending.on_snapshot(on_snapshot)
    print(f"Hôte « {HOST} » prêt", flush=True)

    while True:
        pseudo = todo.get()
        ref = db.collection("requests").document(pseudo)
        try:
            if not claim(db.transaction(), ref):
                continue                 # déjà prise (doublon de la file) ou reprise par Cloud Run
        except Exception:
            traceback.print_exc()
            continue
        busy["pseudo"] = pseudo
        beat()
        print(f"Analyse de {pseudo}", flush=True)
        t0 = time.monotonic()
        try:
            rc = subprocess.run([sys.executable, "-m", "chessan.worker", pseudo],
                                cwd=config.ROOT, timeout=TIMEOUT).returncode
        except subprocess.TimeoutExpired:
            rc = "délai dépassé"
            ref.update({"status": "error", "error": "L'analyse a échoué. Réessaie dans quelques minutes.",
                        "step": None, "finished": firestore.SERVER_TIMESTAMP,
                        "updatedAt": firestore.SERVER_TIMESTAMP})
        print(f"Fin de {pseudo} ({rc}) en {(time.monotonic() - t0) / 60:.1f} min", flush=True)
        busy["pseudo"] = None
        beat()


if __name__ == "__main__":
    main()
