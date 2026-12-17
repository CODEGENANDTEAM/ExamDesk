"""Copy detection between submissions of one assignment (content only).

Three independent signals, each with its own threshold on the assignment:

* exact   - winnowing fingerprints of 5-word shingles of normalised prose
            (case, punctuation and spacing ignored): the share of the smaller
            document's fingerprints found in the other one.
* reworded - passages (sentence windows) embedded on this server
            (uploaddesk.embeddings); two passages match when their cosine
            similarity reaches the assignment's passage similarity. The score is
            the share of a document's passages that match the other document
            without being exact copies.
* code    - for practicals, code blocks are tokenised with identifiers, literals,
            comments and spacing normalised, then winnowed (MOSS-style), so renamed
            variables and reformatting still match. Short shared runs (under
            CODE_MIN_RUN tokens, e.g. one standard call) are ignored.

Expected content is discounted before scoring, for all three signals:
(a) anything in the faculty's starter/template files, and (b) fingerprints or
passages present in at least ``common_share`` % of the submissions (from
COMMON_MIN_SUBMISSIONS submissions on): e.g. the question text everyone copies,
or the standard functions every correct practical uses.
"""
from __future__ import annotations

import math
from dataclasses import dataclass, field

import numpy as np
from django.conf import settings
from django.db import transaction
from django.utils import timezone

from . import embeddings, textproc
from .models import Assignment, Match, Submission

ANALYSIS_VERSION = 1
COMMON_MIN_SUBMISSIONS = 5
MIN_SHARED_TEXT = 8  # shared fingerprints before an exact score can flag (≈ 2 sentences)
MIN_FPS = 5  # a document needs at least this many fingerprints to be scored
CODE_MIN_RUN = 24  # normalised tokens: shorter shared runs are standard snippets
EXACT_COVERED = 0.5  # a passage at least this much inside exact matches is not "reworded"
MERGE_GAP = 40  # characters between matched fingerprints that still form one passage
MAX_PASSAGES = 150


def analysis_key(contains_code: bool) -> int:
    return ANALYSIS_VERSION * 10 + int(bool(contains_code))


def needs_analysis(obj, contains_code: bool, engine) -> bool:
    return obj.analysis_version != analysis_key(contains_code) or obj.engine != engine.name


def analyse(obj, contains_code: bool, engine) -> None:
    """Fill fingerprints, code spans, passage spans and embeddings (not saved)."""
    text = obj.text or ""
    code_spans = textproc.code_blocks(text, set(obj.mono_lines or [])) if contains_code else []
    prose = textproc.outside(code_spans, len(text))
    wt = textproc.words(text, prose)
    k = textproc.TEXT_K
    obj.text_fps = [[h, wt.spans[i][0], wt.spans[i + k - 1][1]] for h, i in textproc.winnow(wt.values, k, textproc.TEXT_W)]
    if code_spans:
        ct = textproc.code_tokens(text, code_spans)
        ck = textproc.CODE_K
        obj.code_fps = [[h, ct.spans[i][0], ct.spans[i + ck - 1][1], i] for h, i in textproc.winnow(ct.values, ck, textproc.CODE_W)]
        obj.code_tokens = len(ct)
    else:
        obj.code_fps, obj.code_tokens = [], 0
    spans = textproc.chunks(text, prose)
    obj.code_spans = [list(s) for s in code_spans]
    obj.chunk_spans = [list(s) for s in spans]
    obj.embeddings = embeddings.to_bytes(engine.embed([text[s:e] for s, e in spans])) if spans else b""
    obj.engine = engine.name
    obj.analysis_version = analysis_key(contains_code)
    obj.analysed_at = timezone.now()


# ------------------------------------------------------------------ in-memory view
@dataclass
class Doc:
    obj: object
    text_fps: list
    code_fps: list
    emb: np.ndarray
    chunk_spans: list
    text_set: set = field(default_factory=set)
    code_set: set = field(default_factory=set)
    excluded_chunks: set = field(default_factory=set)

    @classmethod
    def of(cls, obj, dim: int) -> Doc:
        d = cls(obj, obj.text_fps or [], obj.code_fps or [], embeddings.from_bytes(obj.embeddings, dim), obj.chunk_spans or [])
        d.text_set = {fp[0] for fp in d.text_fps}
        d.code_set = {fp[0] for fp in d.code_fps}
        return d


@dataclass
class Context:
    assignment: Assignment
    threshold: float  # passage cosine
    excluded_text: set
    excluded_code: set
    docs: dict  # submission id -> Doc (current submissions of this assignment)
    earlier: dict  # submission id -> Doc (earlier batches)
    template_count: int = 0
    common_text: int = 0
    common_code: int = 0
    common_chunks: int = 0


def passage_threshold(assignment: Assignment, engine_name: str) -> float:
    if engine_name == "lexical":
        return float(settings.UPLOADDESK_LEXICAL_THRESHOLD)
    return assignment.passage_similarity / 100.0


def build_context(assignment: Assignment, subs, templates, earlier, engine) -> Context:
    dim = engine.dim
    thr = passage_threshold(assignment, engine.name)
    docs = {s.pk: Doc.of(s, dim) for s in subs}
    tdocs = [Doc.of(t, dim) for t in templates]
    tmpl_text = set().union(*(d.text_set for d in tdocs)) if tdocs else set()
    tmpl_code = set().union(*(d.code_set for d in tdocs)) if tdocs else set()
    n = len(docs)
    common_text, common_code = set(), set()
    share = assignment.common_share / 100.0
    if n >= COMMON_MIN_SUBMISSIONS and share > 0:
        need = max(3, math.ceil(share * n))
        for attr, out in (("text_set", common_text), ("code_set", common_code)):
            counts: dict[int, int] = {}
            for d in docs.values():
                for h in getattr(d, attr):
                    counts[h] = counts.get(h, 0) + 1
            out.update(h for h, c in counts.items() if c >= need)
    # Passages: like the template, or in many other submissions.
    tmpl_emb = np.vstack([d.emb for d in tdocs if len(d.emb)]) if any(len(d.emb) for d in tdocs) else None
    ids = list(docs)
    all_emb = [docs[i].emb for i in ids]
    common_chunks = 0
    for i in ids:
        d = docs[i]
        if not len(d.emb):
            continue
        if tmpl_emb is not None:
            d.excluded_chunks |= set(np.nonzero((d.emb @ tmpl_emb.T).max(axis=1) >= thr)[0].tolist())
        if n >= COMMON_MIN_SUBMISSIONS and share > 0:
            hits = np.zeros(len(d.emb), dtype=np.int32)
            for j, other in zip(ids, all_emb):
                if j == i or not len(other):
                    continue
                hits += ((d.emb @ other.T).max(axis=1) >= thr)
            common = set(np.nonzero(hits >= max(2, math.ceil(share * (n - 1))))[0].tolist())
            common_chunks += len(common - d.excluded_chunks)
            d.excluded_chunks |= common
    edocs = {s.pk: Doc.of(s, dim) for s in earlier}
    for d in edocs.values():
        if tmpl_emb is not None and len(d.emb):
            d.excluded_chunks |= set(np.nonzero((d.emb @ tmpl_emb.T).max(axis=1) >= thr)[0].tolist())
    return Context(
        assignment, thr, tmpl_text | common_text, tmpl_code | common_code, docs, edocs,
        template_count=len(tdocs), common_text=len(common_text - tmpl_text), common_code=len(common_code - tmpl_code),
        common_chunks=common_chunks,
    )


# ------------------------------------------------------------------ pair comparison
def _ranges(fps, keep: set) -> list[tuple[int, int, set]]:
    """Merge the character spans of fingerprints whose hash is in ``keep``."""
    spans = sorted((fp[1], fp[2], fp[0]) for fp in fps if fp[0] in keep)
    out: list[list] = []
    for s, e, h in spans:
        if out and s <= out[-1][1] + MERGE_GAP:
            out[-1][1] = max(out[-1][1], e)
            out[-1][2].add(h)
        else:
            out.append([s, e, {h}])
    return [(s, e, hs) for s, e, hs in out]


def _pair_ranges(ra, rb, kind: str) -> list[dict]:
    out = []
    for s, e, hs in ra:
        best = max(rb, key=lambda r: len(hs & r[2]), default=None)
        if best is None or not (hs & best[2]):
            continue
        out.append({"kind": kind, "a": [s, e], "b": [best[0], best[1]]})
    return out


def _code_runs(fps, shared: set, k: int) -> set:
    """Hashes of shared fingerprints inside token runs of at least CODE_MIN_RUN tokens."""
    items = sorted((fp[3], fp[0]) for fp in fps if fp[0] in shared)
    keep, run, run_start, run_end = set(), [], None, None
    for idx, h in items + [(None, None)]:
        if idx is not None and run_end is not None and idx <= run_end:
            run.append(h)
            run_end = max(run_end, idx + k)
            continue
        if run and run_end - run_start >= CODE_MIN_RUN:
            keep.update(run)
        if idx is None:
            break
        run, run_start, run_end = [h], idx, idx + k
    return keep


def _covered(span, ranges) -> float:
    s, e = span
    if e <= s:
        return 0.0
    got = sum(max(0, min(e, re_) - max(s, rs)) for rs, re_, _ in ranges)
    return got / (e - s)


def compare(x: Doc, y: Doc, ctx: Context) -> dict:
    a = ctx.assignment
    out = {"exact": 0.0, "reworded": 0.0, "code": 0.0, "reasons": [], "passages": []}

    # Exact / near-exact prose.
    tx, ty = x.text_set - ctx.excluded_text, y.text_set - ctx.excluded_text
    shared = tx & ty
    denom = min(len(tx), len(ty))
    rx = ry = []
    if denom >= MIN_FPS and shared:
        out["exact"] = round(100.0 * len(shared) / denom, 1)
        rx, ry = _ranges(x.text_fps, shared), _ranges(y.text_fps, shared)
        if out["exact"] >= a.exact_threshold and len(shared) >= MIN_SHARED_TEXT:
            out["reasons"].append("exact")
        out["passages"] += _pair_ranges(rx, ry, "exact")

    # Code structure.
    cx, cy = x.code_set - ctx.excluded_code, y.code_set - ctx.excluded_code
    cshared = cx & cy
    cden = min(len(cx), len(cy))
    if cden >= 3 and cshared:
        k = textproc.CODE_K
        qual = _code_runs(x.code_fps, cshared, k) & _code_runs(y.code_fps, cshared, k)
        if qual:
            out["code"] = round(100.0 * len(qual) / cden, 1)
            if out["code"] >= a.code_threshold:
                out["reasons"].append("code")
            out["passages"] += _pair_ranges(_ranges(x.code_fps, qual), _ranges(y.code_fps, qual), "code")

    # Reworded passages.
    ix = [i for i in range(len(x.emb)) if i not in x.excluded_chunks]
    iy = [i for i in range(len(y.emb)) if i not in y.excluded_chunks]
    if ix and iy:
        sims = x.emb[ix] @ y.emb[iy].T
        best_y, best_sim = sims.argmax(axis=1), sims.max(axis=1)
        col_best = sims.max(axis=0)
        thr = ctx.threshold
        pairs_x = [(ix[r], iy[int(best_y[r])], float(best_sim[r])) for r in range(len(ix)) if best_sim[r] >= thr]
        reworded_x = [p for p in pairs_x if _covered(x.chunk_spans[p[0]], rx) < EXACT_COVERED]
        reworded_y = [iy[c] for c in range(len(iy)) if col_best[c] >= thr and _covered(y.chunk_spans[iy[c]], ry) < EXACT_COVERED]
        min_pairs = 1 if min(len(ix), len(iy)) <= 2 else 2
        if len(reworded_x) >= min_pairs:
            out["reworded"] = round(100.0 * max(len(reworded_x) / len(ix), len(reworded_y) / len(iy)), 1)
            if out["reworded"] >= a.reworded_threshold:
                out["reasons"].append("reworded")
            for i, j, sim in reworded_x:
                out["passages"].append({"kind": "reworded", "a": list(x.chunk_spans[i]), "b": list(y.chunk_spans[j]), "sim": round(sim, 3)})
    out["passages"] = sorted(out["passages"], key=lambda p: p["a"][0])[:MAX_PASSAGES]
    out["score"] = max(out["exact"], out["reworded"], out["code"])
    out["flagged"] = bool(out["reasons"])
    return out


# ------------------------------------------------------------------ running a check
def _ordered(s1: Submission, s2: Submission) -> tuple[Submission, Submission]:
    """(newer, older): the later upload is "a"."""
    return (s1, s2) if (s1.uploaded_at, s1.pk) >= (s2.uploaded_at, s2.pk) else (s2, s1)


def _save_pair(assignment, a: Submission, b: Submission, result: dict, known: dict | None = None) -> None:
    if known is not None:
        existing = known.get(frozenset((a.pk, b.pk)))
    else:
        existing = Match.objects.filter(a=a, b=b).first() or Match.objects.filter(a=b, b=a).first()
    if not result["flagged"]:
        if existing is not None:
            if existing.review == Match.Review.OPEN:
                existing.delete()
            else:
                existing.flagged = False
                existing.save(update_fields=["flagged", "updated_at"])
        return
    m = existing or Match(assignment=assignment, a=a, b=b)
    m.exact_score, m.reworded_score, m.code_score = result["exact"], result["reworded"], result["code"]
    m.score, m.reasons, m.passages, m.flagged = result["score"], result["reasons"], result["passages"], True
    m.save()


def run_check(job, progress=None) -> str:
    """Analyse what needs it, then compare. Returns a one-line summary."""
    assignment = job.assignment
    engine = embeddings.get_engine()
    subs = list(assignment.submissions.filter(is_current=True).select_related("student"))
    templates = list(assignment.templates.all())
    earlier: list[Submission] = []
    if assignment.compare_earlier_batches and assignment.subject_id:
        earlier = list(
            Submission.objects.filter(
                is_current=True, assignment__college=assignment.college, assignment__subject_id=assignment.subject_id,
                assignment__created_at__lt=assignment.created_at,
            ).exclude(assignment=assignment).select_related("student", "assignment")
        )
    if job.kind == job.Kind.SUBMISSION:
        targets = [s for s in subs if job.submission_id == s.pk]
    else:
        targets = subs
    n_pairs = sum(len(subs) - 1 - i for i in range(len(targets))) if job.kind == job.Kind.RECHECK else len(targets) * (len(subs) - 1)
    n_pairs += len(targets) * len(earlier)
    to_analyse = [(t, assignment.contains_code) for t in templates] + [(s, assignment.contains_code) for s in subs]
    to_analyse += [(e, e.assignment.contains_code) for e in earlier]
    to_analyse = [(o, c) for o, c in to_analyse if needs_analysis(o, c, engine)]
    total = len(to_analyse) + n_pairs
    done = 0

    def tick(n=1):
        nonlocal done
        done += n
        if progress:
            progress(done, total)

    if progress:
        progress(0, total)
    for obj, code in to_analyse:
        analyse(obj, code, engine)
        obj.save(update_fields=["code_spans", "text_fps", "code_fps", "code_tokens", "chunk_spans", "embeddings", "engine", "analysis_version", "analysed_at"])
        tick()
    ctx = build_context(assignment, subs, templates, earlier, engine)
    flagged = 0
    ids = [s.pk for s in subs]
    known = {frozenset((m.a_id, m.b_id)): m for m in Match.objects.filter(a_id__in=ids)}
    known.update({frozenset((m.a_id, m.b_id)): m for m in Match.objects.filter(b_id__in=ids)})
    with transaction.atomic():
        if job.kind == job.Kind.SUBMISSION:
            pairs = [(t, s) for t in targets for s in subs if s.pk != t.pk]
        else:
            pairs = [(subs[i], subs[j]) for i in range(len(subs)) for j in range(i + 1, len(subs))]
        for s1, s2 in pairs:
            a, b = _ordered(s1, s2)
            result = compare(ctx.docs[a.pk], ctx.docs[b.pk], ctx)
            _save_pair(assignment, a, b, result, known)
            flagged += result["flagged"]
            tick()
        for t in targets:
            for e in earlier:
                result = compare(ctx.docs[t.pk], ctx.earlier[e.pk], ctx)
                _save_pair(assignment, t, e, result, known)
                flagged += result["flagged"]
                tick()
        # Older versions are no longer compared; unreviewed flags on them are dropped.
        Match.objects.filter(assignment=assignment, review=Match.Review.OPEN).exclude(a__is_current=True, b__is_current=True).delete()
        refresh_scores(assignment)
        done_ids = [s.pk for s in targets] + ([job.submission_id] if job.submission_id else [])
        Submission.objects.filter(pk__in=done_ids).update(check_status=Submission.Check.DONE)
    return (
        f"{len(targets)} submission(s) checked against {len(subs) - (1 if job.kind == job.Kind.SUBMISSION else 0)} others"
        + (f" and {len(earlier)} from earlier batches" if earlier else "")
        + f"; {flagged} flagged pair(s); engine {engine.name}; ignored as expected: {ctx.common_text} text and"
        f" {ctx.common_code} code fingerprints, {ctx.common_chunks} passages common to many submissions"
        + (f", plus {ctx.template_count} template file(s)" if ctx.template_count else "")
    )


def refresh_scores(assignment: Assignment) -> None:
    best: dict[int, float] = {}
    for a_id, b_id, score in Match.objects.filter(assignment=assignment, flagged=True).values_list("a_id", "b_id", "score"):
        for sid in (a_id, b_id):
            best[sid] = max(best.get(sid, 0.0), score)
    for sub in assignment.submissions.filter(is_current=True):
        score = best.get(sub.pk, 0.0)
        if sub.top_score != score or sub.flagged != (sub.pk in best):
            sub.top_score, sub.flagged = score, sub.pk in best
            sub.save(update_fields=["top_score", "flagged"])
