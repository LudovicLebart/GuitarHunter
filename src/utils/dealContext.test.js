import { test } from 'node:test';
import assert from 'node:assert/strict';
import { DEAL_CONTEXT_HEADER, historyHasDealContext } from './dealContext.js';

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

import { buildUnseenPhotosNote } from './dealContext.js';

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
