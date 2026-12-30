import React from 'react';
import { formatPrice } from '../utils/leaf';
import { NOTE_BARS, NOTE_STYLES, exclusionLines, noteOf, noteRange, noteSummary, penaltyLines, scenarioText } from '../utils/leafNote';

// Affichage de la note Leaf (`analysis.note`) : pastille et raison dans la liste, détail complet dans la fiche. Aucun calcul ici.

const PILL = 'inline-flex items-center gap-1 px-2 py-0.5 rounded-full border text-[11px] font-bold';

/** Pastille « 41 / 100 · À questionner · entre 24 et 58 », ou rien sans note. */
export const NoteBadge = ({ deal }) => {
    const note = noteOf(deal);
    if (!note) return null;
    return (
        <span className={`${PILL} ${NOTE_STYLES[note.group]}`}>
            <span className="text-sm leading-none">{note.score}</span>/ 100 · {note.group_label}
            {noteRange(note) && <span className="font-normal opacity-80">· {noteRange(note)}</span>}
        </span>
    );
};

/** Une ligne sous la pastille : raison de l'exclusion, sinon ce qu'il reste à demander. */
export const NoteReason = ({ deal }) => {
    const note = noteOf(deal);
    const text = noteSummary(note);
    return text ? <p className={`text-xs ${note.group === 'ECARTEE' ? 'text-rose-300' : 'text-slate-400'}`}>{text}</p> : null;
};

const RangeBar = ({ note }) => (
    <div className="relative h-2.5 rounded-full bg-slate-800" role="img" aria-label={`Note ${note.score} sur 100, ${noteRange(note) || 'sans incertitude'}`}>
        <div className={`absolute inset-y-0 rounded-full opacity-40 ${NOTE_BARS[note.group]}`} style={{ left: `${note.low}%`, width: `${Math.max(1, note.high - note.low)}%` }} />
        <div className={`absolute -inset-y-0.5 w-1 rounded ${NOTE_BARS[note.group]}`} style={{ left: `calc(${note.score}% - 2px)` }} />
    </div>
);

const Part = ({ part }) => (
    <li>
        <div className="flex items-baseline justify-between gap-2 text-sm text-slate-300">
            <span className="font-bold">{part.label}</span>
            <span className="whitespace-nowrap">{part.points.toLocaleString('fr-CA')} / {part.max}</span>
        </div>
        <div className="mt-1 h-1.5 rounded-full bg-slate-800"><div className="h-full rounded-full bg-slate-400" style={{ width: `${Math.min(100, (100 * part.points) / part.max)}%` }} /></div>
        <p className="mt-0.5 text-xs text-slate-500">{part.detail}{part.high > part.low ? ` · de ${part.low.toLocaleString('fr-CA')} à ${part.high.toLocaleString('fr-CA')} points selon la réponse` : ''}</p>
    </li>
);

/** Panneau de la fiche : la note, d'où viennent les points, ce qui est retiré, ce qui manque. */
export const NotePanel = ({ deal }) => {
    const note = noteOf(deal);
    if (!note) return null;
    const penalties = penaltyLines(note);
    const scenarios = scenarioText(note);
    return (
        <section className="rounded-2xl border border-slate-800 bg-slate-900/60 p-4 space-y-3">
            <div className="flex items-baseline justify-between gap-2">
                <h3 className="text-sm font-black text-slate-200">Note</h3>
                <NoteBadge deal={deal} />
            </div>
            <RangeBar note={note} />
            {exclusionLines(note).map((line) => <p key={line} className="text-sm text-rose-300">{line}</p>)}
            {note.missing?.length > 0 && <p className="text-sm text-sky-300">À demander au vendeur : {note.missing.join(', ')}.</p>}
            {scenarios && <p className="text-xs text-slate-400">Selon la jauge de batterie, {scenarios}.</p>}
            <ul className="space-y-2.5">{(note.parts || []).map((p) => <Part key={p.key} part={p} />)}</ul>
            {penalties.length > 0 && (
                <ul className="space-y-1">{penalties.map((p) => <li key={p.key} className="text-sm text-amber-300">−{p.points} : {p.text}</li>)}</ul>
            )}
            <p className="text-[11px] text-slate-500">
                Avec les taxes : au moins {formatPrice(note.total)}. Pour rester dans ton budget, le prix demandé ne doit pas dépasser {formatPrice(note.max_offer)}.
                La TVQ peut être calculée sur la valeur estimative si elle est plus haute que le prix.
            </p>
        </section>
    );
};
