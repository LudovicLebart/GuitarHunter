// Première ligne du contexte d'annonce envoyé au modèle (voir buildDealContextText dans geminiChatService.js).
export const DEAL_CONTEXT_HEADER = "Contexte de l'annonce (déjà analysée par Guitar Hunter AI) :";

// Le modèle a-t-il DÉJÀ vu le contexte de l'annonce dans l'historique rejoué (`[{role, parts}]`, déjà alterné par
// sanitizeHistory) ? Sert à décider s'il faut l'envoyer avec le prochain message (2026-11-01) : « premier message » ne suffit
// pas, car une conversation dont le tout premier tour est parti sans contexte (échec, ancienne version) ne le recevrait jamais.
export const historyHasDealContext = (history = []) => history.some((turn) => turn.role === 'user'
    && (turn.parts || []).some((part) => typeof part?.text === 'string' && part.text.includes(DEAL_CONTEXT_HEADER)));

const MAX_LISTED_REFS = 8;
const hasParts = (msg) => Array.isArray(msg?.parts) && msg.parts.length > 0;

// Photos que le modèle ne peut PAS voir ni rappeler (2026-12-20) : le contexte de l'annonce, et donc les refs des photos de la
// galerie, n'était donné qu'une fois. Une photo ajoutée à la galerie ensuite, ou jointe dans un message dont l'envoi a échoué
// (tour sans réponse, ignoré de l'historique rejoué), n'avait aucun ref connu du modèle : il répondait « 1 photo sur 1 ».
// `photoRefIndex` vient de buildPhotoRefIndex, `messages` est la liste brute du fil, `history` l'historique rejoué (déjà
// assaini) et `sentDealRefs` les refs jointes en direct à ce tour-ci (premier message). Retourne le texte à ajouter au message,
// ou null s'il n'y a rien à signaler.
export const buildUnseenPhotosNote = (photoRefIndex, messages, history = [], sentDealRefs = []) => {
    if (!photoRefIndex?.refToLocation) return null;
    const historyText = history.flatMap((turn) => (turn.parts || []).map((p) => (typeof p?.text === 'string' ? p.text : ''))).join('\n');
    const answeredIds = new Set();
    (messages || []).forEach((msg, i) => {
        const next = messages[i + 1];
        if (msg.role === 'user' && next?.role === 'model' && hasParts(msg) && hasParts(next)) answeredIds.add(msg.id);
    });
    const sent = new Set(sentDealRefs);
    // Anciens placeholders (sans ref) : « [Photo 2/6 de l'annonce d'origine … Déjà disponible dans la galerie … ] » — les N premières
    // photos de la galerie étaient alors celles du premier message ; seules les suivantes sont nouvelles.
    let legacyCount = 0;
    for (const m of historyText.matchAll(/\[Photo \d+\/(\d+) de l'annonce d'origine[^\]]*\]/g)) {
        if (!/ref: d-/.test(m[0])) legacyCount = Math.max(legacyCount, Number(m[1]));
    }
    let dealIndex = 0;
    const galleryRefs = [];
    const chatRefs = [];
    for (const [ref, location] of photoRefIndex.refToLocation) {
        if (location.kind === 'deal') {
            if (dealIndex++ < legacyCount) continue;
            if (!sent.has(ref) && !historyText.includes(ref)) galleryRefs.push(ref);
        } else if (!answeredIds.has(location.messageId)) {
            chatRefs.push(ref);
        }
    }
    if (!galleryRefs.length && !chatRefs.length) return null;
    // Plafond : les plus récentes d'abord ; les autres seront signalées aux tours suivants (le bloc, persisté, rend les listées « vues »).
    const cap = (refs) => (refs.length > MAX_LISTED_REFS
        ? `${refs.slice(-MAX_LISTED_REFS).join(', ')} (+${refs.length - MAX_LISTED_REFS} autres, signalées plus tard)`
        : refs.join(', '));
    // Le texte est persisté et rejoué : il ne doit pas supposer que l'outil de rappel existe encore (il peut être retiré en cours de tour).
    const lines = ["[Photos de l'annonce que tu n'as PAS sous les yeux dans cette conversation (ajoutées à la galerie ou jointes dans un message resté sans réponse). Ne dis pas que tu n'y as pas accès : si elles sont utiles à la question et que l'outil request_photo_review t'est disponible, appelle-le avec leur ref exact."];
    if (galleryRefs.length) lines.push(`Galerie : ${cap(galleryRefs)}.`);
    if (chatRefs.length) lines.push(`Jointes par l'utilisateur : ${cap(chatRefs)}.`);
    lines.push(']');
    return lines.join(' ');
};
