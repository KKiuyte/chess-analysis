"""Analyse d'un pseudo demandée depuis l'appli, de la collecte à la publication.

Tourne sur le serveur « maison » (chessan/hote.py, quand la Cloud Function lui confie la
demande), dans le job Cloud Run « analyse » (lancé par la Cloud Function quand « maison » ne
répond pas) ou à la main :

    .venv/bin/python -m chessan.worker <pseudo>

L'état est gardé dans Cloud Storage (gs://<bucket>/players/<pseudo>.tar.gz : base SQLite
+ cache chess.com) : chaque mise à jour n'analyse que les nouvelles parties.
L'avancement est écrit dans requests/{pseudo}, que l'appli affiche en direct.

Analyse répartie : si le travail est assez long ([app] cost_per_machine), la machine lancée par
la fonction (« coordinatrice ») découpe les parties en petits paquets (file d'attente dans
gs://<bucket>/runs/<run>/) et lance des machines d'appoint (même job, `--shard <pseudo> <run>`).
Chaque machine, coordinatrice comprise, réserve le paquet suivant (création atomique de
claim-<i>), le traite, recommence : les machines rapides en font plus, celles qui démarrent
tard moins, et tout finit ensemble. Un paquet réservé mais jamais rendu (machine plantée) est
refait par la coordinatrice.

Sur « maison » (variable CHESSAN_HOST), la coordinatrice est le serveur lui-même : toutes les
machines Cloud Run sont des machines d'appoint. Pour un nouveau joueur, elles sont lancées dès
le départ et démarrent pendant la récupération des parties sur chess.com (elles attendent la
file d'attente, ou s'arrêtent si elle n'arrive pas). Dossier de travail : CHESSAN_WORKDIR,
vidé pour le joueur à chaque analyse (comme un conteneur neuf sur Cloud Run).
"""
import io
import json
import os
import shutil
import sys
import tarfile
import threading
import time
import traceback
from pathlib import Path

from . import analyze, bilan, collect, config, dashboard, db, exercises, publish

REGION = "europe-west1"
HOST = os.environ.get("CHESSAN_HOST")              # nom du serveur coordinateur (« maison »), sinon None
SHARD_WAIT = 20 * 60                               # attente max de la file par une machine lancée d'avance (s)


class Abandon(Exception):
    """Fin normale sans analyse (pas assez de parties…) : message montré tel quel dans l'appli."""


def _bucket(cfg):
    from google.cloud import storage
    return storage.Client(project="analyse-echecs").bucket(cfg["app"]["bucket"])


def _blob(cfg, pseudo):
    return _bucket(cfg).blob(f"players/{pseudo}.tar.gz")


def restore(cfg, pseudo):
    blob = _blob(cfg, pseudo)
    if not blob.exists():
        return False
    data_dir = cfg["db_path"].parent
    data_dir.mkdir(parents=True, exist_ok=True)
    with tarfile.open(fileobj=io.BytesIO(blob.download_as_bytes()), mode="r:gz") as tar:
        tar.extractall(data_dir, filter="data")
    return True


def save(cfg, pseudo):
    # La base est en WAL : on reporte d'abord dans chess.db tout ce qui est encore dans chess.db-wal,
    # sinon l'archive perdrait les dernières écritures (parties analysées, bilan…).
    import sqlite3
    c = sqlite3.connect(cfg["db_path"], timeout=30)
    c.execute("PRAGMA wal_checkpoint(TRUNCATE)")
    c.close()
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:gz") as tar:
        tar.add(cfg["db_path"], arcname="chess.db")
        if cfg["raw_dir"].exists():
            tar.add(cfg["raw_dir"], arcname="raw")
    _blob(cfg, pseudo).upload_from_string(buf.getvalue(), content_type="application/gzip")


def player_config(pseudo):
    cfg = config.load(user=pseudo)
    if pseudo not in config.players():
        # Joueur venu de l'appli : toutes les cadences, gardées ensuite selon le nombre de parties.
        cfg["time_classes"] = {tc: dict(v) for tc, v in cfg["app"]["time_classes"].items()}
        cfg["exercises"]["players"] = [pseudo]
        cfg["max_games"] = cfg["app"]["max_games"]
    # Sur Cloud Run, os.cpu_count() ne reflète pas les cœurs alloués : le job fixe ENGINE_PROCESSES.
    cfg["engine"]["processes"] = int(os.environ.get("ENGINE_PROCESSES") or os.cpu_count() or 1)
    cfg["engine"]["nice"] = int(os.environ.get("ENGINE_NICE") or 0)
    work = os.environ.get("CHESSAN_WORKDIR")
    if work:
        work = Path(work).expanduser()
        cfg["db_path"] = work / "data" / pseudo / "chess.db"
        cfg["raw_dir"] = work / "data" / pseudo / "raw"
        cfg["out_dir"] = work / "output" / pseudo
    return cfg


def fresh_workdir(cfg):
    """Dossiers du joueur vidés : l'état vient tout entier du bucket, comme dans un conteneur neuf."""
    for d in (cfg["db_path"].parent, cfg["out_dir"]):
        shutil.rmtree(d, ignore_errors=True)


class Progress:
    """Parties terminées, ajoutées au compteur commun requests/{pseudo}.progressDone (toutes les
    machines y contribuent) au plus toutes les 2 s."""
    def __init__(self, req):
        self.req, self.pending, self.last = req, 0, time.monotonic()

    def add(self):
        self.pending += 1
        if time.monotonic() - self.last >= 2:
            self.flush()

    def flush(self):
        from firebase_admin import firestore
        if self.pending:
            self.req.update({"progressDone": firestore.Increment(self.pending)})
            self.pending = 0
        self.last = time.monotonic()


def _session():
    import google.auth
    from google.auth.transport.requests import AuthorizedSession
    creds, _ = google.auth.default(scopes=["https://www.googleapis.com/auth/cloud-platform"])
    return AuthorizedSession(creds)


def helpers_for(cfg, tasks):
    """Machines Cloud Run d'appoint : une par tranche de travail [app].cost_per_machine, au plus machines_max
    machines en tout. Sur Cloud Run, la coordinatrice compte pour une ; sur « maison », toutes sont en appoint
    (le serveur fait seul les petits travaux : moins d'une tranche, quelques minutes)."""
    total = sum(analyze.cost(t) for t in tasks)
    n = min(cfg["app"]["machines_max"], int(total // cfg["app"]["cost_per_machine"]))
    if HOST:
        return n
    if not os.environ.get("CLOUD_RUN_JOB"):
        return 0
    return max(1, n) - 1


def launch_helpers(pseudo, run_id, n):
    """Lance n machines d'appoint (une exécution du job, n tâches) ; nom de l'exécution, ou None."""
    try:
        job = os.environ.get("CLOUD_RUN_JOB", "analyse")
        r = _session().post(f"https://run.googleapis.com/v2/projects/analyse-echecs/locations/{REGION}/jobs/{job}:run",
                            json={"overrides": {"containerOverrides": [{"args": ["--shard", pseudo, run_id]}],
                                                "taskCount": n}})
        r.raise_for_status()
        return r.json()["metadata"]["name"]
    except Exception:
        traceback.print_exc()
        print("Machines d'appoint indisponibles : tous les paquets sur cette machine", flush=True)
        return None


def chunks_of(tasks, size):
    """Paquets consécutifs de coût ≈ size. Les profondeurs les plus fortes d'abord (daily, rapide) : leurs
    positions sont les plus longues, mieux vaut qu'elles ne restent pas pour la fin quand les machines
    d'appoint s'arrêtent ; à profondeur égale, les parties récentes d'abord (ordre de pending_tasks)."""
    tasks = sorted(tasks, key=lambda t: -t[0][3].get("depth", 0))
    out, cur, load = [], [], 0.0
    for t in tasks:
        cur.append(t)
        load += analyze.cost(t)
        if load >= size:
            out.append(cur)
            cur, load = [], 0.0
    if cur:
        out.append(cur)
    return out


def _claim(bucket, run_id, i):
    """Réserve le paquet i : la création échoue si une autre machine l'a déjà réservé."""
    from google.api_core.exceptions import PreconditionFailed
    try:
        bucket.blob(f"runs/{run_id}/claim-{i}").upload_from_string(b"", if_generation_match=0)
        return True
    except PreconditionFailed:
        return False


def distributed(cfg, con, pseudo, tasks, helpers, status, early=None):
    """Analyse répartie. early : (run_id, exécution) des machines lancées d'avance, ou None."""
    bucket = _bucket(cfg)
    run_id = early[0] if early else f"{pseudo}-{int(time.time())}"
    chunks = chunks_of(tasks, cfg["app"]["chunk_cost"])
    for i, chunk in enumerate(chunks):
        bucket.blob(f"runs/{run_id}/chunk-{i}.json").upload_from_string(json.dumps(chunk))
    bucket.blob(f"runs/{run_id}/plan.json").upload_from_string(json.dumps({"chunks": len(chunks)}))
    if early:
        execution = early[1]
    else:
        execution = launch_helpers(pseudo, run_id, helpers)
    if execution:
        print(f"Analyse répartie : {len(chunks)} paquets, {helpers} machine(s) d'appoint "
              f"({execution.split('/')[-1]})", flush=True)
    status(machines=helpers + 1 if execution else 1)

    # La coordinatrice dépile la file comme les autres (et tout, si l'appoint n'a pas démarré).
    mine = set()
    for i, chunk in enumerate(chunks):
        if _claim(bucket, run_id, i):
            analyze.analyze(cfg, con, chunk)
            mine.add(i)
    print(f"Coordinatrice : {len(mine)} paquet(s) sur {len(chunks)}", flush=True)

    todo, session = set(range(len(chunks))) - mine, _session()
    while todo:
        for i in sorted(todo):
            blob = bucket.blob(f"runs/{run_id}/result-{i}.json")
            if blob.exists():
                for game_id, key, rows in json.loads(blob.download_as_bytes()):
                    analyze.save_game(con, game_id, key, rows)
                todo.discard(i)
        if not todo:
            break
        ex = session.get(f"https://run.googleapis.com/v2/{execution}").json() if execution else {"completionTime": 1}
        if ex.get("completionTime"):
            time.sleep(3)            # dernier résultat éventuellement en cours d'écriture
            for i in sorted(todo):
                if not bucket.blob(f"runs/{run_id}/result-{i}.json").exists():
                    print(f"Paquet {i} réservé mais jamais rendu : refait ici", flush=True)
                    analyze.analyze(cfg, con, chunks[i])
                    todo.discard(i)
        else:
            time.sleep(2)
    for blob in bucket.list_blobs(prefix=f"runs/{run_id}/"):
        blob.delete()


def run_shard(pseudo, run_id):
    """Machine d'appoint : dépile la file de paquets et dépose le résultat de chacun dans le bucket."""
    pseudo = pseudo.lower()
    cfg = player_config(pseudo)
    bucket = _bucket(cfg)
    # Machine lancée d'avance (nouveau joueur, coordinatrice « maison ») : la file n'existe pas encore.
    plan, limit = bucket.blob(f"runs/{run_id}/plan.json"), time.monotonic() + SHARD_WAIT
    while not plan.exists():
        if time.monotonic() > limit:
            print("File d'attente jamais créée : arrêt", flush=True)
            return
        time.sleep(3)
    n = json.loads(plan.download_as_bytes())["chunks"]
    progress = Progress(publish.client(cfg).collection("requests").document(pseudo))
    task = int(os.environ.get("CLOUD_RUN_TASK_INDEX", 0))
    done = 0
    for i in range(n):
        if not _claim(bucket, run_id, i):
            continue
        chunk = json.loads(bucket.blob(f"runs/{run_id}/chunk-{i}.json").download_as_bytes())
        out = []

        def on_game(game_id, key, rows):
            out.append([game_id, key, rows])
            progress.add()

        analyze.evaluate(chunk, cfg["engine"], cfg["engine"]["processes"], on_game)
        progress.flush()
        bucket.blob(f"runs/{run_id}/result-{i}.json").upload_from_string(json.dumps(out))
        done += 1
    print(f"Machine d'appoint {task} : {done} paquet(s) sur {n}", flush=True)


def preview(con):
    """Dernière partie du joueur, rejouée sur l'écran d'attente pendant l'analyse."""
    g = con.execute("SELECT * FROM games ORDER BY end_time DESC LIMIT 1").fetchone()
    if not g:
        return None
    moves = [r[0] for r in con.execute("SELECT uci FROM moves WHERE game_id = ? ORDER BY ply", (g["id"],))]
    return {"adversaire": g["opponent"], "elo": g["opp_elo"], "couleur": g["color"], "resultat": g["result"],
            "date": g["date"], "cadence": g["time_class"], "coups": moves[:300]}


def run(pseudo):
    from firebase_admin import firestore
    pseudo = pseudo.lower()
    cfg = player_config(pseudo)
    req = publish.client(cfg).collection("requests").document(pseudo)

    def status(**kw):
        req.set({**kw, "updatedAt": firestore.SERVER_TIMESTAMP}, merge=True)

    def throttled(field):
        """Avancement « i / n » écrit au plus toutes les 2 s (et toujours au début et à la fin)."""
        last = [0.0]
        def f(i, n):
            now = time.monotonic()
            if i in (0, n) or now - last[0] >= 2:
                last[0] = now
                status(**{field: [i, n]})
        return f

    # Relance nocturne (functions/index.js, relanceNocturne) : fin notée dans autoFinished, pas dans finished,
    # pour ne pas retarder la prochaine mise à jour demandée par le joueur (6 h après « finished »).
    auto = bool((req.get().to_dict() or {}).get("auto"))
    fin = "autoFinished" if auto else "finished"
    early = None                     # (run_id, exécution) des machines d'appoint lancées d'avance

    # Étapes (champ « stage ») : 0 récupération, 1 analyse Stockfish, 2 dashboards et exercices, 3 publication.
    try:
        status(status="running", stage=0, step="Récupération de tes parties sur chess.com", started=firestore.SERVER_TIMESTAMP,
               progress=None, progressDone=0, progressTotal=None, machines=None, exProgress=None,
               found=None, skipped=None, preview=None, error=None)
        if os.environ.get("CHESSAN_WORKDIR"):     # jamais sans dossier dédié : data/ sert au site local
            fresh_workdir(cfg)
        known = restore(cfg, pseudo)
        if HOST and not known:
            # Nouveau joueur : beaucoup de parties à analyser. Les machines d'appoint démarrent
            # (30-60 s) pendant la récupération des parties, au lieu de l'attendre.
            run_id = f"{pseudo}-{int(time.time())}"
            execution = launch_helpers(pseudo, run_id, cfg["app"]["machines_max"])
            if execution:
                early = (run_id, execution)
                print(f"Nouveau joueur : {cfg['app']['machines_max']} machine(s) d'appoint lancées d'avance", flush=True)
        con = db.connect(cfg["db_path"])
        before = con.execute("SELECT COUNT(*) FROM games").fetchone()[0]
        collect.ingest(cfg, con, collect.collect(cfg, con))
        new_games = con.execute("SELECT COUNT(*) FROM games").fetchone()[0] - before

        since = cfg["since"].isoformat()
        counts = dict(con.execute("SELECT time_class, COUNT(*) FROM games WHERE date >= ? GROUP BY time_class",
                                  (since,)).fetchall())
        min_default = cfg["app"]["min_games"]
        found = {tc: counts.get(tc, 0) for tc in cfg["time_classes"] if counts.get(tc, 0)}
        kept, skipped = {}, []
        for tc, v in cfg["time_classes"].items():
            need = v.get("min_games", min_default)
            if counts.get(tc, 0) >= need:
                kept[tc] = v
            elif counts.get(tc, 0):
                skipped.append({"tc": tc, "n": counts[tc], "min": need})
        cfg["skipped"] = skipped
        status(found=found, skipped=skipped, preview=preview(con))
        if not kept:
            raise Abandon(f"Pas assez de parties classées depuis le {cfg['since'].strftime('%d/%m/%Y')} : "
                          f"il en faut au moins {min_default} dans une cadence (3 en daily).")
        cfg["time_classes"] = kept

        tasks = analyze.pending_tasks(cfg, con)
        if auto and not new_games and not tasks:
            print("Relance nocturne : aucune nouvelle partie, rien à refaire", flush=True)
            save(cfg, pseudo)             # cache chess.com à jour (mois en cours relu)
            status(status="done", stage=4, step=None, **{fin: firestore.SERVER_TIMESTAMP})
            con.close()
            return
        helpers = helpers_for(cfg, tasks)
        status(stage=1, step="Analyse de tes parties par Stockfish", progressTotal=len(tasks), machines=1)
        progress = Progress(req)
        cfg["on_game"] = progress.add
        if early and tasks:
            # Déjà lancées : elles prennent leur part, même si le travail s'avère petit.
            distributed(cfg, con, pseudo, tasks, cfg["app"]["machines_max"], status, early)
            early = None
        elif helpers > 0:
            distributed(cfg, con, pseudo, tasks, helpers, status)
        else:
            analyze.analyze(cfg, con, tasks)
        progress.flush()

        # Première publication dès que possible : dashboards + quelques exercices (les erreurs les
        # plus coûteuses). Les autres exercices sont faits ensuite, sans le dire, puis republiés :
        # l'appli ne recharge pas la page affichée, la nouvelle version vient au changement d'onglet.
        status(stage=2, step="Préparation des dashboards et des exercices")
        cfg["on_ex_progress"] = throttled("exProgress")
        # Cadences dont le premier bilan IA va être rédigé : annoncé dans le dashboard en attendant.
        if bilan.api_key(cfg):
            cfg["bilan_pending"] = {tc for tc in cfg["time_classes"]
                                    if dashboard.latest_bilan(con, tc) is None and bilan.due(cfg, con, tc)[0]}
        dashboard.build(cfg, con)

        # Bilans IA (Claude) lancés tout de suite, en parallèle des exercices : ils n'ont besoin que
        # des dashboards et passent leur temps à attendre la réponse de l'API (connexion à part).
        bilans = {"done": []}

        def write_bilans():
            c = db.connect(cfg["db_path"])
            try:
                bilans["done"] = bilan.run(cfg, c)
            except Exception:
                traceback.print_exc()
            finally:
                c.close()
        writer = threading.Thread(target=write_bilans)
        if cfg.get("bilan_pending") or bilan.api_key(cfg):
            writer.start()

        exercises.build(cfg, con, first=cfg["app"]["first_exercises"])
        status(stage=3, step="Publication")
        save(cfg, pseudo)
        publish.publish(cfg)
        status(status="done", stage=4, step=None, **{fin: firestore.SERVER_TIMESTAMP})

        cfg["on_ex_progress"] = None
        try:
            exercises.build(cfg, con)
            save(cfg, pseudo)
            publish.publish(cfg)
        except Exception:
            traceback.print_exc()            # la première publication reste en place
        if writer.is_alive() or writer.ident:
            writer.join()
        done = bilans["done"]
        # Republier si un bilan est arrivé, ou si un bilan annoncé n'a pas pu être rédigé
        # (le dashboard revient alors aux conseils automatiques).
        if done or cfg.get("bilan_pending"):
            cfg["bilan_pending"] = set()
            try:
                dashboard.build(cfg, con)
                save(cfg, pseudo)
                publish.publish(cfg)
            except Exception:
                traceback.print_exc()
        con.close()
    except Abandon as e:
        status(status="error", error=str(e), step=None, finished=firestore.SERVER_TIMESTAMP)
    except Exception:
        traceback.print_exc()
        status(status="error", error="L'analyse a échoué. Réessaie dans quelques minutes.",
               step=None, finished=firestore.SERVER_TIMESTAMP)
        sys.exit(1)
    finally:
        if early:
            # Machines lancées d'avance mais pas de file (abandon, erreur, rien à analyser) : on les libère.
            try:
                _bucket(cfg).blob(f"runs/{early[0]}/plan.json").upload_from_string(json.dumps({"chunks": 0}))
            except Exception:
                traceback.print_exc()


if __name__ == "__main__":
    if len(sys.argv) == 4 and sys.argv[1] == "--shard":
        run_shard(sys.argv[2], sys.argv[3])
    elif len(sys.argv) == 2:
        run(sys.argv[1])
    else:
        sys.exit(__doc__)
