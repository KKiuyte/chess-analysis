# Analyse de mes parties chess.com

Récupère les parties chess.com d'un ou plusieurs joueurs via l'API publique, les stocke en SQLite, analyse leurs
coups avec Stockfish et génère un dashboard HTML autonome par joueur et par cadence, plus une page d'exercices tirés de
leurs erreurs.

Pages publiées : https://kkiuyte.github.io/chess-analysis/

Projet personnel, non affilié à chess.com.

## Lancer

```bash
cd ~/chess-analysis
.venv/bin/python run.py                  # collecte → analyse moteur → dashboards → exercices → site
.venv/bin/python run.py collect          # une étape seulement (collect | analyze | dashboard | exercises | site)
.venv/bin/python run.py --user yoy008    # un seul joueur
```

Sans `--user`, la commande traite le joueur principal (`username`) puis chaque joueur de `[players]`.

Résultat : `output/<pseudo>/dashboard-<cadence>.html`, des fichiers autonomes à ouvrir dans
un navigateur (Chart.js et les polices sont chargés depuis un CDN). Les mêmes pages
sans squelette HTML (`output/<pseudo>/fragments/`), pour la publication en page claude.ai.
L'étape `site` copie les pages de tous les joueurs dans `docs/` avec un index : c'est ce que sert GitHub Pages
(branche `main`, dossier `/docs`). Pour mettre le site à jour : `run.py`, puis commit et push de `docs/`.

Tout est incrémental, on peut relancer sans risque :
- **collecte** : seuls le mois en cours et les mois pas encore complets en cache sont re-téléchargés ;
- **analyse** : seules les parties pas encore analysées (ou analysées avec une autre limite moteur) passent dans
  Stockfish. Chaque partie est enregistrée dès qu'elle est finie : un Ctrl-C ne perd que les parties en cours.

## Appli web (Firebase, en construction)

https://analyse-echecs.web.app : connexion Google, on donne son pseudo chess.com, puis on voit ses dashboards et
ses exercices. La progression des exercices est gardée dans le compte.

- **Projet Firebase** `analyse-echecs` (plan gratuit Spark) : Hosting + Authentication (Google) + Firestore (eur3).
- **Appli** : `app/public/index.html`, un seul fichier. Les pages sont les templates de `templates/`, copiés dans
  `app/public/views/` au déploiement et remplis avec les données Firestore, une iframe par onglet (gardée en vie :
  on retrouve l'exercice ou la partie en cours en revenant sur l'onglet).
- **Interface** : quatre onglets, en haut sur ordinateur, en bas sur téléphone : *Bilan* (un dashboard par cadence,
  choisie dans la page ; sections Bilan, Résultats, Ouvertures, Erreurs en onglets), *Exercices*, *Parties*,
  *Répertoire* (Fuites, Positions). Un exercice ou la relecture d'une partie tient sur un écran, sans défilement :
  l'échiquier se dimensionne à la place disponible, côte à côte avec le panneau quand l'écran est large. Un seul
  bandeau à la fois (mise à jour en cours, nouveautés depuis la dernière visite, cadence sans dashboard), fermé une
  fois pour toutes. Le thème et la mise à jour des parties sont dans le menu du compte.
- **Dialogue page ↔ appli** : `window.chessApp` (progression des exercices, filtre demandé par « S'entraîner »,
  partie à ouvrir, dashboards disponibles, date de la visite précédente). Sans lui (GitHub Pages, claude.ai), les
  pages s'affichent en autonome, avec leur titre et leur bouton de thème.
- **Accès sur invitation** : `invites/{adresse e-mail}` (ou `invites/{uid}`), exigé à la création du profil. Le compte
  administrateur invite depuis l'appli (menu du compte, « Inviter quelqu'un » : ajouter, voir, retirer) ou avec
  `python -m chessan.invite`. Retirer une invitation n'enlève pas l'accès d'un compte déjà inscrit.
- **Firestore** : `players/{pseudo}` et `players/{pseudo}/pages/{id}` (écrits par l'étape `publish`),
  `users/{uid}` (pseudo choisi), `progress/{uid}` (exercices), `requests/{pseudo}` (analyses demandées, pas encore
  traitées automatiquement). Règles dans `firestore.rules`.
- **Étape `publish`** : envoie `output/<pseudo>/data/*.json` dans Firestore avec la clé de compte de service
  `secrets/firebase-publisher.json` (non versionnée). Sans clé, l'étape est ignorée.
- **Analyse à la demande (plan Blaze)** : quand `requests/{pseudo}` passe à `pending` (nouveau pseudo, « Mettre à
  jour mes parties », « Réessayer »), la Cloud Function `lancerAnalyse` (`functions/index.js`) lance le job Cloud Run
  `analyse` (europe-west1, 8 vCPU, `ENGINE_PROCESSES=8`, 3 h max, compte `analyse-job`), qui exécute `python -m chessan.worker <pseudo>`
  et écrit son avancement dans la demande. Base SQLite et cache chess.com de chaque joueur :
  `gs://analyse-echecs-data/players/<pseudo>.tar.gz`. Réglages des joueurs venus de l'appli : section `[app]` de
  `config.toml` (cadences, au plus 600 parties par cadence). Une relance au plus toutes les 6 h (règles Firestore).
- **Serveur coordinateur « maison »** (`chessan/hote.py`, service `deploy/chessan-hote.service`) : s'il a donné
  signe de vie depuis moins de 90 s (`workers/maison`), `lancerAnalyse` lui confie la demande (`runner: "maison"`)
  au lieu de lancer Cloud Run — sauf demande d'un joueur pendant qu'il est occupé. Il exécute le même
  `chessan.worker` (dossier de travail `work/`, vidé à chaque analyse) : seul pour les petits travaux (mises à jour,
  moins de `cost_per_machine`), en coordinateur de machines Cloud Run d'appoint sinon ; pour un nouveau joueur,
  elles sont lancées dès le départ et démarrent pendant la récupération des parties. Secours (`secoursAnalyse`,
  toutes les 2 min) : une demande confiée à « maison » et pas prise part sur Cloud Run (tout de suite s'il est hors
  ligne, après 5 min s'il est occupé ; la relance nocturne attend son tour). Clé : `secrets/analyse-job.json`
  (compte `analyse-job`). Journal : `journalctl --user -u chessan-hote -f`.
- **Fréquentation** : l'appli écrit `usage/{uid}/days/{AAAA-MM-JJ}` (visites séparées de 30 min, minutes actives,
  onglets ouverts ; au plus une écriture par minute), lisible par l'administrateur seul.
  `.venv/bin/python -m chessan.usage [jours] [pseudo]` : résumé par compte, ou détail jour par jour d'un pseudo
  (avec les exercices faits, tirés de `progress/{uid}`).
- **Bilan IA (Claude Opus 5.5)** : `chessan/bilan.py`. Pour chaque cadence d'au moins 50 parties, un dossier de faits
  Stockfish → un bilan court au format imposé (portrait, 2 points forts, 3 priorités avec entraînement dans l'appli,
  plan sur 2 semaines, objectifs), affiché en tête du dashboard à la place des conseils automatiques. Refait après
  20 nouvelles parties ou 7 jours, avec le bilan précédent pour suivre les objectifs. Table `bilans` de la base.
  Clé : `secrets/anthropic-api-key` sur la VM (non versionnée), secret `anthropic-api-key` (Secret Manager) dans le
  job. Coût mesuré : ~0,08 $ par bilan. Étape `run.py bilan`.
- **Déployer** : `firebase deploy --only hosting,firestore:rules,functions` (`--only hosting` suffit après un changement
  de `app/public/index.html` ou de `templates/`)
- **Mises en ligne automatiques** (GitHub Actions, sur `main` ; ou à la main : onglet Actions, « Run workflow ») :
  `deploy-hosting.yml` (l'appli : `app/`, `templates/`, `firebase.json`), `deploy-rules.yml` (`firestore.rules`),
  `build-worker.yml` (image du job : `chessan/`, `templates/`, `config.toml`, `run.py`, `Dockerfile`). Secret du dépôt
  `FIREBASE_SERVICE_ACCOUNT_ANALYSE_ECHECS` : clé JSON d'un compte de service du projet, avec les rôles
  « Administrateur Firebase Hosting » et « Lecteur de clés API » (appli), « Administrateur des règles Firebase »
  (règles), « Rédacteur Artifact Registry » (image). Les fonctions restent déployées depuis la VM
  (`firebase deploy --only functions`).
- **Image du job** : `europe-west1-docker.pkg.dev/analyse-echecs/analyse/worker:latest` (le job prend la dernière
  image). À la main : Cloud Build sur le `Dockerfile`.

## Installation (déjà faite sur la VM)

```bash
python3 -m venv .venv && .venv/bin/pip install chess
# Stockfish officiel (binaire générique x86-64) dans bin/stockfish :
curl -LO https://github.com/official-stockfish/Stockfish/releases/download/sf_19/stockfish-linux-x86-64-universal.tar.gz
tar xzf stockfish-linux-x86-64-universal.tar.gz && cp stockfish/stockfish-linux-x86-64-universal bin/stockfish
# Email de contact envoyé à chess.com dans le User-Agent (fichier non versionné) :
echo 'contact = "moi@example.com"' > config.local.toml    # ou : export CHESS_CONTACT=moi@example.com
```

`config.local.toml` (non versionné) complète et remplace `config.toml` : c'est là que va l'email de contact.

## Paramètres (`config.toml`)

| Clé | Rôle |
|---|---|
| `username` | joueur principal |
| `contact` | email mis dans le User-Agent des requêtes : dans `config.local.toml` ou `CHESS_CONTACT`, pas dans `config.toml` |
| `players.<pseudo>` | autres joueurs ; leurs clés (ex. `time_classes`) remplacent celles de premier niveau |
| `period.months` / `period.since` | 6 derniers mois calendaires, ou une date de début explicite |
| `filters` | parties classées seulement, échecs standard seulement |
| `time_classes.<cadence>` | une cadence = un dashboard ; `depth = N` ou `time = s` ; `min_games` optionnel |
| `engine` | chemin du binaire, nombre de process, threads, hash, priorité `nice` |
| `classification` | seuils imprécision / erreur / gaffe, positions déjà décidées ignorées |
| `phases` | 12 coups d'ouverture, finale à ≤ 13 points de pièces pour un camp |
| `openings` | « fréquente à faible score » : au moins N parties et score < X % |
| `exercises` | joueurs qui ont une page d'exercices, profondeur, nombre d'exercices, tolérance d'un coup accepté |

Changer la limite moteur d'une cadence relance l'analyse de ses parties au prochain `run.py`. Les seuils de
classification et d'ouvertures s'appliquent à la génération du dashboard, sans relancer le moteur. Les phases sont
calculées à l'ingestion : après avoir modifié `[phases]`, supprimer `data/<pseudo>/chess.db` et relancer.

## Méthode

- **Ouvertures** : nom tiré du header `ECOUrl` (ex. `Sicilian-Defense-Najdorf-Variation-6.Bg5` → famille
  *Sicilian Defense*, variante *Najdorf Variation*), code `ECO` en secours. Score = (V + ½ N) / parties.
- **Moteur** : chaque position est évaluée une fois à la limite configurée ; pour chacun de mes coups on compare
  l'évaluation avant (avec le meilleur coup) et après. Les mats valent ±10 000 cp.
- **% de gain** : `50 + 50 × (2 / (1 + exp(−0,00368208 × cp)) − 1)`, du point de vue du joueur.
- **Classement** par % de gain perdu : imprécision ≥ 10, erreur ≥ 20, gaffe ≥ 30. Les coups joués dans une position
  déjà perdue (< 5 %) ou déjà gagnée qui le reste (> 95 % avant, > 90 % après) ne sont pas comptés.
- **Phases** : ouverture = coups 1 à 12 ; finale = un des deux camps a ≤ 13 points hors pions et rois
  (C/F = 3, T = 5, D = 9) ; sinon milieu de partie.

## Diagnostic et conseils

`chessan/insights.py` calcule, sur toute la période d'une cadence, des cartes classées par priorité :
pendule (pertes au temps, retard sur l'adversaire, gaffes selon le temps restant), types de gaffes (matériel laissé en
prise, capture gagnante ratée, mat concédé ou raté : heuristique sur la position, sans moteur), phase la plus fragile,
positions gagnantes non converties, ouvertures (% de gain à la sortie de l'ouverture comparé au score final), tilt
et fatigue (score après une défaite, au fil d'une session). Les conseils sont générés par des règles à partir de ces
chiffres et changent quand les données changent.

## Exercices

`chessan/exercises.py` reprend les erreurs et gaffes (≥ 20 points de % de gain perdus) faites dans des positions encore
jouables (≥ 30 % avant le coup), une par position, les plus coûteuses d'abord. Chaque position est réévaluée en
multipv sur **tous** les coups légaux (profondeur 12, en cache dans la table `exercise_evals`) : la page note
n'importe quel coup et montre la réponse de l'adversaire à un mauvais coup. Trois thèmes, répartis à parts égales :
*Trouve le mat* (le meilleur coup mate), *Trouve le coup gagnant* (un ou deux coups seulement conviennent),
*Joue un coup sûr* (plusieurs coups conviennent, il fallait éviter la gaffe). Un coup est accepté s'il perd moins de
8 points par rapport au meilleur ; pour un mat, il faut un mat aussi rapide.

Sur claude.ai, la progression est synchronisée par compte (capability `db`) ; sur GitHub Pages, elle reste dans le
navigateur.

## Fichiers

```
config.toml          paramètres
run.py               commande unique
chessan/collect.py   API chess.com (retry/backoff sur 429) → cache data/<pseudo>/raw/AAAA-MM.json → SQLite
chessan/openings.py  famille / variante depuis ECOUrl
chessan/phases.py    ouverture / milieu / finale
chessan/analyze.py   Stockfish multi-process, persistance partie par partie
chessan/insights.py  diagnostic et conseils
chessan/dashboard.py agrégats → JSON embarqué dans templates/dashboard.html
chessan/exercises.py positions d'exercices → templates/exercises.html
chessan/site.py      docs/ pour GitHub Pages
data/<pseudo>/chess.db tables games, moves (avec pendule) + analyzed_games, archives
```
