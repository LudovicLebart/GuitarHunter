// Note Leaf (sur 100) : mise en forme PURE de `analysis.note`, calculée par le bot (backend/leaf/note.py, réglages dans backend/leaf/leaf_settings.json).
// Rien n'est recalculé ici : points, seuils, libellés et raisons viennent du bot. Testé avec `node --test` (leafNote.test.js).

export const NOTE_STYLES = {
    BONNE: 'bg-emerald-500/15 text-emerald-300 border-emerald-500/30',
    A_QUESTIONNER: 'bg-sky-500/15 text-sky-300 border-sky-500/30',
    FAIBLE: 'bg-amber-500/15 text-amber-300 border-amber-500/30',
    ECARTEE: 'bg-rose-500/15 text-rose-300 border-rose-500/30',
};
export const NOTE_BARS = { BONNE: 'bg-emerald-400', A_QUESTIONNER: 'bg-sky-400', FAIBLE: 'bg-amber-400', ECARTEE: 'bg-rose-400' };

/** Note d'une annonce, ou null (annonce pas encore notée, note illisible). */
export const noteOf = (deal) => {
    const n = deal?.analysis?.note;
    return n && Number.isFinite(n.score) && n.group in NOTE_STYLES ? n : null;
};
export const isExcluded = (deal) => noteOf(deal)?.group === 'ECARTEE';
/** { kept, excluded } dans l'ordre reçu. Une annonce sans note reste avec les autres : ne jamais la cacher. */
export const splitExcluded = (deals) => ({ kept: (deals || []).filter((d) => !isExcluded(d)), excluded: (deals || []).filter(isExcluded) });

const TWIN = ' (lu dans une annonce qui semble être la même voiture)';
/** « En panne ou pour pièces : « ne demarre pas » ». Les chiffres (barres, taxes) sont affichés sans guillemets : ce ne sont pas des citations. */
const reasonText = (r, quoted) => `${r.label}${r.evidence ? ` : ${quoted ? `« ${r.evidence} »` : r.evidence}` : ''}${r.twin ? TWIN : ''}`;
const COMPUTED = new Set(['BATTERIE_FAIBLE', 'HORS_BUDGET']);
export const exclusionLines = (note) => (note?.exclusions || []).map((e) => reasonText(e, !COMPUTED.has(e.code)));
export const penaltyLines = (note) => (note?.penalties || []).map((p) => ({ key: p.code, points: p.points, text: reasonText(p, true) }));

/** Phrase courte de la liste : pourquoi elle est écartée, sinon ce qui manque. '' si tout est connu. */
export const noteSummary = (note) => {
    if (!note) return '';
    if (note.exclusions?.length) return exclusionLines(note).join(' · ');
    return note.missing?.length ? `À demander : ${note.missing.join(', ')}` : '';
};
/** « entre 24 et 58 », ou '' quand la fourchette est réduite à la note. */
export const noteRange = (note) => (note && note.high > note.low ? `entre ${note.low} et ${note.high}` : '');
/** « 12 barres : 61 · 11 barres : 51 » : la note selon la réponse du vendeur. */
export const scenarioText = (note) => (note?.scenarios || []).map((s) => `${s.bars} barres : ${s.score}`).join(' · ');

const COVERED = new Set(['soh_unknown', 'km_unknown', 'battery_unknown', 'battery_24_possible']);
/** Drapeaux que la note ne dit pas déjà (elle liste ce qui manque). Sans note : tous. */
export const flagsBesideNote = (deal) => (noteOf(deal) ? (deal.flags || []).filter((f) => !COVERED.has(f)) : deal?.flags || []);
