// Annonces INVENTÉES (dépôt public).
import test from 'node:test';
import assert from 'node:assert/strict';
import { exclusionLines, flagsBesideNote, isExcluded, noteOf, noteRange, noteSummary, penaltyLines, scenarioText, splitExcluded } from './leafNote.js';
import { SORTS, filterAndSortDeals } from './leaf.js';

const note = (score, group = 'A_QUESTIONNER', extra = {}) => ({ score, low: score - 10, high: score + 10, group, group_label: group, parts: [], penalties: [], exclusions: [], missing: [], ...extra });
const deal = (id, n, extra = {}) => ({ id, price: 4000, flags: [], analysis: n ? { note: n } : {}, ...extra });

test('noteOf : note lisible ou null', () => {
    assert.equal(noteOf(deal('a', note(41))).score, 41);
    for (const bad of [null, undefined, {}, deal('a', null), deal('a', { score: 'x', group: 'BONNE' }), deal('a', { score: 4, group: 'AUTRE' })]) assert.equal(noteOf(bad), null);
});

test('annonces écartées à part ; une annonce sans note n\'est jamais cachée', () => {
    const deals = [deal('a', note(60, 'ECARTEE')), deal('b', null), deal('c', note(20, 'FAIBLE'))];
    const { kept, excluded } = splitExcluded(deals);
    assert.deepEqual([kept.map((d) => d.id), excluded.map((d) => d.id)], [['b', 'c'], ['a']]);
    assert.equal(isExcluded(deals[1]), false);
    assert.deepEqual(splitExcluded(null), { kept: [], excluded: [] });
});

test('raisons : extrait entre guillemets, chiffres sans guillemets, annonce jumelle signalée', () => {
    const n = note(30, 'ECARTEE', { exclusions: [{ code: 'EN_PANNE', label: 'En panne', evidence: 'ne demarre pas' }, { code: 'BATTERIE_FAIBLE', label: 'Batterie trop faible', evidence: '7 barres sur 12', twin: true }] });
    assert.deepEqual(exclusionLines(n), ['En panne : « ne demarre pas »', 'Batterie trop faible : 7 barres sur 12 (lu dans une annonce qui semble être la même voiture)']);
    assert.equal(noteSummary(n), exclusionLines(n).join(' · '));
    assert.deepEqual(penaltyLines({ penalties: [{ code: 'ROUILLE', label: 'Rouille signalée', points: 12, evidence: 'rouille' }] }), [{ key: 'ROUILLE', points: 12, text: 'Rouille signalée : « rouille »' }]);
});

test('ce qui manque, fourchette et scénarios', () => {
    assert.equal(noteSummary(note(41, 'A_QUESTIONNER', { missing: ['santé de la batterie', 'kilométrage'] })), 'À demander : santé de la batterie, kilométrage');
    assert.equal(noteSummary(note(41)), '');
    assert.equal(noteSummary(null), '');
    assert.equal(noteRange(note(41)), 'entre 31 et 51');
    assert.equal(noteRange({ low: 5, high: 5 }), '');
    assert.equal(scenarioText({ scenarios: [{ bars: 12, score: 61 }, { bars: 11, score: 51 }] }), '12 barres : 61 · 11 barres : 51');
});

test('drapeaux déjà dits par la note : retirés seulement s\'il y a une note', () => {
    const flags = ['soh_unknown', 'photo_km_mismatch', 'km_unknown'];
    assert.deepEqual(flagsBesideNote(deal('a', note(41), { flags })), ['photo_km_mismatch']);
    assert.deepEqual(flagsBesideNote(deal('a', null, { flags })), flags);
});

test('tri par note : la meilleure d\'abord, le prix départage, sans note en dernier dans les deux sens', () => {
    const deals = [deal('sans', null), deal('b', note(41), { price: 4500 }), deal('a', note(41)), deal('top', note(70))];
    assert.deepEqual(filterAndSortDeals(deals, { sort: 'note' }).map((d) => d.id), ['top', 'a', 'b', 'sans']);
    assert.equal(filterAndSortDeals(deals, { sort: 'note', reverse: true }).at(-1).id, 'sans');
    assert.equal(Object.keys(SORTS)[0], 'note');
});
