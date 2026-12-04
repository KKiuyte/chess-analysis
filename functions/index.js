// Quand une demande requests/{pseudo} passe à « pending » (création par l'appli, ou relance d'une
// mise à jour) : confiée au serveur « maison » s'il est en ligne (chessan/hote.py), sinon job Cloud
// Run « analyse » comme avant.
// « maison » en ligne = signe de vie (workers/maison.seen) de moins de 90 s ; une demande d'un joueur
// ne lui est confiée que s'il n'est pas déjà occupé (la relance nocturne, elle, attend son tour).
const { onDocumentWritten } = require("firebase-functions/v2/firestore");
const { logger } = require("firebase-functions");
const { JobsClient } = require("@google-cloud/run").v2;
const { FieldValue, getFirestore, Timestamp } = require("firebase-admin/firestore");
require("firebase-admin/app").initializeApp();

const REGION = "europe-west1";
const JOB = `projects/analyse-echecs/locations/${REGION}/jobs/analyse`;
const jobs = new JobsClient();
const HOST = "maison";
const HOST_FRESH_MS = 90e3;

async function hostAvailable(auto) {
  const w = (await getFirestore().collection("workers").doc(HOST).get()).data();
  const fresh = w?.seen?.toMillis && Date.now() - w.seen.toMillis() < HOST_FRESH_MS;
  return Boolean(fresh && (auto || !w.busy));
}

function runCloud(pseudo) {
  return jobs.runJob({ name: JOB, overrides: { containerOverrides: [{ args: [pseudo] }] } });
}

exports.lancerAnalyse = onDocumentWritten({ document: "requests/{pseudo}", region: REGION }, async (event) => {
  const before = event.data?.before?.data();
  const after = event.data?.after?.data();
  if (!after || after.status !== "pending") return;
  // Déjà « pending » avant : ne relancer que si la demande a été renouvelée (nouvelle date).
  if (before?.status === "pending" && before.created?.isEqual?.(after.created)) return;
  const pseudo = event.params.pseudo;
  try {
    if (await hostAvailable(Boolean(after.auto))) {
      await event.data.after.ref.update({ status: "queued", runner: HOST, step: "En file d'attente", error: null, updatedAt: FieldValue.serverTimestamp() });
      logger.info(`analyse confiée à ${HOST} pour ${pseudo}`);
      return;
    }
    await runCloud(pseudo);
    await event.data.after.ref.update({ status: "queued", runner: "cloud", step: "En file d'attente", error: null, updatedAt: FieldValue.serverTimestamp() });
    logger.info(`analyse lancée sur Cloud Run pour ${pseudo}`);
  } catch (e) {
    logger.error(`lancement impossible pour ${pseudo}`, e);
    await event.data.after.ref.update({
      status: "error", error: "Impossible de lancer l'analyse pour l'instant.",
      finished: FieldValue.serverTimestamp(), updatedAt: FieldValue.serverTimestamp(),
    });
  }
});

// Mise à jour automatique chaque nuit à 4 h (heure de Paris) : une demande « pending » par pseudo dont
// un compte s'est connecté depuis moins de 30 jours (users/{uid}.seen, écrit par l'appli), sauf analyse
// déjà en cours. Le job s'arrête aussitôt s'il n'y a aucune nouvelle partie ; le bilan IA garde ses
// propres règles (20 nouvelles parties ou 7 jours), la relance nocturne ne coûte donc aucun jeton de plus.
const { onSchedule } = require("firebase-functions/v2/scheduler");
const ACTIVE_DAYS = 30;

exports.relanceNocturne = onSchedule({ schedule: "0 4 * * *", timeZone: "Europe/Paris", region: REGION }, async () => {
  const db = getFirestore();
  const limit = Date.now() - ACTIVE_DAYS * 86400e3;
  const seen = {};                       // pseudo → dernière connexion (tous comptes confondus)
  for (const d of (await db.collection("users").get()).docs) {
    const { pseudo, seen: s } = d.data();
    if (pseudo && s?.toMillis) seen[pseudo] = Math.max(seen[pseudo] || 0, s.toMillis());
  }
  let launched = 0, skipped = 0;
  for (const [pseudo, t] of Object.entries(seen)) {
    if (t < limit) { skipped++; continue; }
    const ref = db.collection("requests").doc(pseudo);
    const r = (await ref.get()).data();
    if (r && ["pending", "queued", "running"].includes(r.status)) { skipped++; continue; }
    await ref.set({ pseudo, status: "pending", auto: true, created: Timestamp.now() }, { merge: true });
    launched++;
  }
  logger.info(`relance nocturne : ${launched} lancée(s), ${skipped} ignorée(s)`);
});

// Secours, toutes les 2 minutes : une demande confiée à « maison » est relancée sur Cloud Run
// - en attente : tout de suite si « maison » ne donne plus signe de vie, après 5 minutes pour une
//   demande d'un joueur (« maison » occupé) ; la relance nocturne attend son tour s'il est en ligne ;
// - en cours : si « maison » ne donne plus signe de vie (panne, coupure réseau en pleine analyse).
// Délai au pire, « maison » tombé : 90 s sans signe de vie + 2 min entre deux passages.
// Transaction : « maison » ne peut plus prendre une demande reprise.
const QUEUE_MAX_MS = 5 * 60e3;

exports.secoursAnalyse = onSchedule({ schedule: "every 2 minutes", region: REGION }, async () => {
  const db = getFirestore();
  const mine = await db.collection("requests").where("runner", "==", HOST).where("status", "in", ["queued", "running"]).get();
  if (mine.empty) return;
  const alive = await hostAvailable(true);
  for (const d of mine.docs) {
    const taken = await db.runTransaction(async (tx) => {
      const r = (await tx.get(d.ref)).data();
      if (!["queued", "running"].includes(r?.status) || r.runner !== HOST) return false;
      if (alive) {
        if (r.status === "running" || r.auto) return false;
        if (Date.now() - (r.updatedAt?.toMillis?.() ?? 0) < QUEUE_MAX_MS) return false;
      }
      tx.update(d.ref, { status: "queued", runner: "cloud", step: "En file d'attente", updatedAt: FieldValue.serverTimestamp() });
      return true;
    });
    if (!taken) continue;
    try {
      await runCloud(d.id);
      logger.info(`secours : ${d.id} relancé sur Cloud Run (${alive ? "maison occupé" : "maison hors ligne"})`);
    } catch (e) {
      logger.error(`secours impossible pour ${d.id}`, e);
      await d.ref.update({ status: "error", error: "Impossible de lancer l'analyse pour l'instant.",
        finished: FieldValue.serverTimestamp(), updatedAt: FieldValue.serverTimestamp() });
    }
  }
});
