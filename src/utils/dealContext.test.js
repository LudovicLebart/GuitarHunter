import { test } from 'node:test';
import assert from 'node:assert/strict';
import { DEAL_CONTEXT_HEADER, historyHasDealContext, buildUnseenPhotosNote } from './dealContext.js';

test('un historique vide n\'a pas le contexte de l\'annonce', () => {
    assert.equal(historyHasDealContext([]), false);
    assert.equal(historyHasDealContext(undefined), false);
});

test('le contexte est reconnu dans un tour utilisateur de l\'historique rejoué', () => {
    const history = [
        { role: 'user', parts: [{ text: `${DEAL_CONTEXT_HEADER}\nTitre : Guitare\n\nQuestion` }, { text: '[Photo 1/3 …]' }] },
        { role: 'model', parts: [{ text: 'Réponse' }] },
    ];
    assert.equal(historyHasDealContext(history), true);
});

test('une conversation dont le premier tour est parti sans contexte le réclame encore', () => {
    const history = [
        { role: 'user', parts: [{ text: 'Prépare le plan de restauration' }] },
        { role: 'model', parts: [{ text: 'Je n\'ai pas la fiche.' }] },
    ];
    assert.equal(historyHasDealContext(history), false);
});

test('le texte du modèle qui cite le contexte ne compte pas', () => {
    assert.equal(historyHasDealContext([{ role: 'model', parts: [{ text: DEAL_CONTEXT_HEADER }] }]), false);
});

const idx = (entries) => ({ refToLocation: new Map(entries) });

test('une photo ajoutée à la galerie après le 1er message est signalée avec son ref', () => {
    const photoRefIndex = idx([['d-aaaaaa', { kind: 'deal' }], ['d-bbbbbb', { kind: 'deal' }]]);
    const history = [
        { role: 'user', parts: [{ text: '[Photo 1/1 de l\'annonce d\'origine — ref: d-aaaaaa — rappelle-la]' }] },
        { role: 'model', parts: [{ text: 'ok' }] },
    ];
    const note = buildUnseenPhotosNote(photoRefIndex, [], history);
    assert.match(note, /d-bbbbbb/);
    assert.doesNotMatch(note, /d-aaaaaa/);
});

test('une photo jointe dans un tour resté sans réponse est signalée, pas celle d\'un tour répondu', () => {
    const photoRefIndex = idx([['c-1-1', { kind: 'chat', messageId: 1 }], ['c-3-1', { kind: 'chat', messageId: 3 }]]);
    const messages = [
        { id: 1, role: 'user', parts: [{ text: 'a' }] }, { id: 2, role: 'model', parts: [{ text: 'b' }] },
        { id: 3, role: 'user', parts: [{ text: 'c' }] },
    ];
    const note = buildUnseenPhotosNote(photoRefIndex, messages, []);
    assert.match(note, /c-3-1/);
    assert.doesNotMatch(note, /c-1-1/);
});

test('rien à signaler quand tout a été vu ou envoyé en direct', () => {
    const photoRefIndex = idx([['d-aaaaaa', { kind: 'deal' }]]);
    assert.equal(buildUnseenPhotosNote(photoRefIndex, [], [], ['d-aaaaaa']), null);
    assert.equal(buildUnseenPhotosNote(null, [], []), null);
});

test('ancien placeholder sans ref : les photos d\'origine ne sont pas signalées, seule la nouvelle l\'est', () => {
    const photoRefIndex = idx([['d-a', { kind: 'deal' }], ['d-b', { kind: 'deal' }], ['d-c', { kind: 'deal' }]]);
    const history = [
        { role: 'user', parts: [{ text: "[Photo 2/2 de l'annonce d'origine — non dupliquée ici. Déjà disponible dans la galerie de l'annonce.]" }] },
        { role: 'model', parts: [{ text: 'ok' }] },
    ];
    const note = buildUnseenPhotosNote(photoRefIndex, [], history);
    assert.match(note, /d-c/);
    assert.doesNotMatch(note, /d-a|d-b/);
});

test('la liste est plafonnée aux plus récentes', () => {
    const entries = Array.from({ length: 12 }, (_, i) => [`d-${String(i).padStart(2, '0')}`, { kind: 'deal' }]);
    const note = buildUnseenPhotosNote(idx(entries), [], []);
    assert.match(note, /d-11/);
    assert.doesNotMatch(note, /d-00/);
    assert.match(note, /\+4 autres/);
});

test('le texte persisté ne suppose pas que l\'outil de rappel existe', () => {
    const note = buildUnseenPhotosNote(idx([['d-a', { kind: 'deal' }]]), [], []);
    assert.match(note, /que l'outil request_photo_review t'est disponible/);
});
