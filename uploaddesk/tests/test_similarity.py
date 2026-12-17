"""Copy detection end to end: real .docx/PDF bytes -> upload -> background job -> flagged pairs."""
from django.test import override_settings

from uploaddesk import jobs, services, textproc
from uploaddesk.embeddings import WordPiece, get_engine, model_dir
from uploaddesk.models import CheckJob, Match, Submission

from .helpers import (
    CODE_A, CODE_B_RENAMED, CODE_COMMON, CODE_OTHER, CODE_THIRD, ESSAY_A, ESSAY_A_REWORDED, ESSAY_B, ESSAY_C, ESSAY_D,
    ESSAY_E, UploadDeskTestCase, make_docx, make_pdf, model_or_skip, upload,
)


class SimilarityMixin:
    def submit(self, assignment, student, data: bytes, name: str) -> Submission:
        f = upload(data, name)
        data, extracted, sha = services.read_upload(f, assignment.accepted_kinds)
        with self.captureOnCommitCallbacks(execute=True):
            return services.save_submission(assignment, student, f, data, extracted, sha, "10.0.0.5")

    def run_checks(self):
        jobs.run_pending()

    def pair(self, s1, s2):
        return Match.objects.filter(a=s1, b=s2).first() or Match.objects.filter(a=s2, b=s1).first()

    def flagged_pairs(self, assignment):
        return {frozenset((m.a.student.roll_no, m.b.student.roll_no)) for m in Match.objects.filter(assignment=assignment, flagged=True)}


class TextSimilarityTests(SimilarityMixin, UploadDeskTestCase):
    def test_exact_copy_flagged_across_formats_and_names(self):
        a = self.make_assignment()
        s1 = self.submit(a, self.students[0], make_docx(ESSAY_A), "photosynthesis_final.docx")
        # Same text, different format, different file name, different author metadata.
        s2 = self.submit(a, self.students[1], make_pdf(ESSAY_A), "my own work.pdf")
        self.submit(a, self.students[2], make_docx(ESSAY_B), "photosynthesis_final.docx")
        self.run_checks()
        m = self.pair(s1, s2)
        self.assertIsNotNone(m)
        self.assertTrue(m.flagged)
        self.assertIn("exact", m.reasons)
        self.assertGreaterEqual(m.exact_score, 80)
        self.assertTrue(any(p["kind"] == "exact" for p in m.passages))
        s1.refresh_from_db()
        self.assertTrue(s1.flagged)
        self.assertEqual(s1.check_status, Submission.Check.DONE)

    def test_partial_copy_with_edits_is_flagged_with_matched_spans(self):
        a = self.make_assignment()
        s1 = self.submit(a, self.students[0], make_docx(ESSAY_A + ESSAY_C), "a.docx")
        # Half the essay copied, with case/punctuation changed, plus their own text.
        copied = [s.upper().replace(",", "") for s in ESSAY_A[:4]]
        s2 = self.submit(a, self.students[1], make_docx(ESSAY_B + copied), "b.docx")
        self.run_checks()
        m = self.pair(s1, s2)
        self.assertTrue(m and m.flagged and "exact" in m.reasons)
        self.assertEqual((m.a, m.b), (s2, s1))  # "a" is the later upload
        span = next(p for p in m.passages if p["kind"] == "exact")
        self.assertIn("CHLOROPLASTS", s2.text[span["a"][0]:span["a"][1]])
        self.assertIn("chloroplasts", s1.text[span["b"][0]:span["b"][1]])
        self.assertNotIn("french", s2.text[span["a"][0]:span["a"][1]].lower())

    def test_unrelated_documents_are_not_flagged(self):
        a = self.make_assignment()
        for student, essay in zip(self.students, (ESSAY_A, ESSAY_B, ESSAY_C, ESSAY_D, ESSAY_E)):
            self.submit(a, student, make_docx(essay), "assignment.docx")  # same file name for everyone
        self.run_checks()
        self.assertEqual(self.flagged_pairs(a), set())

    def test_same_file_name_and_metadata_do_not_match(self):
        a = self.make_assignment()
        s1 = self.submit(a, self.students[0], make_docx(ESSAY_A, author="Lab PC 7"), "Assignment1.docx")
        s2 = self.submit(a, self.students[1], make_docx(ESSAY_B, author="Lab PC 7"), "Assignment1.docx")
        self.run_checks()
        self.assertIsNone(self.pair(s1, s2))

    def test_template_text_is_not_counted(self):
        a = self.make_assignment()
        question = [
            "Question: Explain in detail the process by which green plants convert light energy into chemical energy, and discuss the factors that limit its rate.",
            "Answer in at least five hundred words, cite your textbook chapter, and include one labelled diagram of a chloroplast.",
        ]
        f = upload(make_docx(question), "question paper.docx")
        data, ext, sha = services.read_upload(f, ["docx", "pdf"])
        services.save_template(a, f, data, ext, sha, self.faculty)
        s1 = self.submit(a, self.students[0], make_docx(question + ESSAY_B), "a.docx")
        s2 = self.submit(a, self.students[1], make_docx(question + ESSAY_C), "b.docx")
        self.run_checks()
        self.assertIsNone(self.pair(s1, s2))
        # Control: without the template the shared question text is flagged as an exact copy.
        b = self.make_assignment(code="CDEFGH")
        t1 = self.submit(b, self.students[0], make_docx(question + ESSAY_B), "a.docx")
        t2 = self.submit(b, self.students[1], make_docx(question + ESSAY_C), "b.docx")
        self.run_checks()
        self.assertIn("exact", self.pair(t1, t2).reasons)

    def test_resubmission_replaces_the_flagged_version(self):
        a = self.make_assignment()
        s1 = self.submit(a, self.students[0], make_docx(ESSAY_A), "a.docx")
        s2 = self.submit(a, self.students[1], make_docx(ESSAY_A), "b.docx")
        self.run_checks()
        self.assertTrue(self.pair(s1, s2).flagged)
        s3 = self.submit(a, self.students[1], make_docx(ESSAY_D), "b.docx")
        self.run_checks()
        self.assertEqual(s3.version, 2)
        self.assertIsNone(self.pair(s1, s2))  # unreviewed flag on a replaced version is dropped
        self.assertIsNone(self.pair(s1, s3))


class RewordedTests(SimilarityMixin, UploadDeskTestCase):
    def setUp(self):
        super().setUp()
        model_or_skip(self)

    def test_onnx_engine_and_tokenizer(self):
        self.assertEqual(get_engine().name, "onnx")
        tok = WordPiece(model_dir() / "vocab.txt")
        self.assertEqual(tok.ids("Hello, world!"), [101, 7592, 1010, 2088, 999, 102])
        self.assertEqual(tok.ids("unaffable")[:1], [101])

    def test_reworded_copy_flagged(self):
        a = self.make_assignment()
        s1 = self.submit(a, self.students[0], make_docx(ESSAY_A), "a.docx")
        s2 = self.submit(a, self.students[1], make_docx(ESSAY_A_REWORDED), "b.docx")
        s3 = self.submit(a, self.students[2], make_docx(ESSAY_D), "c.docx")
        self.run_checks()
        m = self.pair(s1, s2)
        self.assertIsNotNone(m, "reworded copy should be flagged")
        self.assertIn("reworded", m.reasons)
        self.assertNotIn("exact", m.reasons)
        self.assertGreaterEqual(m.reworded_score, 50)
        self.assertTrue(any(p["kind"] == "reworded" and p["sim"] >= 0.8 for p in m.passages))
        # Same subject area (both science), different content: not flagged.
        self.assertIsNone(self.pair(s1, s3))
        self.assertIsNone(self.pair(s2, s3))

    def test_reworded_unrelated_set_not_flagged(self):
        a = self.make_assignment()
        for student, essay in zip(self.students, (ESSAY_A_REWORDED, ESSAY_B, ESSAY_C, ESSAY_D, ESSAY_E)):
            self.submit(a, student, make_docx(essay), "x.docx")
        self.run_checks()
        self.assertEqual(self.flagged_pairs(a), set())


@override_settings(UPLOADDESK_EMBEDDING="lexical")
class CodeSimilarityTests(SimilarityMixin, UploadDeskTestCase):
    def practical(self, **kw):
        return self.make_assignment(title="Lab 3: primes", kind="practical", contains_code=True, **kw)

    def test_code_blocks_detected_in_prose(self):
        text = "\n".join(["Aim: print the primes up to a limit.", "Program:"] + CODE_A + ["Output: the primes are listed.", "Conclusion: it works for every input I tried."])
        blocks = textproc.code_blocks(text)
        self.assertEqual(len(blocks), 1)
        code = text[blocks[0][0]:blocks[0][1]]
        self.assertIn("int is_prime", code)
        self.assertNotIn("Conclusion", code)

    def test_renamed_variables_and_reformatting_flagged(self):
        a = self.practical()
        intro1 = ["Aim: to find all prime numbers up to a given limit and report how many there are and their sum."]
        intro2 = ["Objective: list the primes below n, then count them and add them up, as asked in the lab sheet."]
        s1 = self.submit(a, self.students[0], make_docx(intro1, code=CODE_A), "lab3.docx")
        s2 = self.submit(a, self.students[1], make_docx(intro2 + CODE_B_RENAMED), "lab3_final.docx")  # code as plain text, not monospaced
        s3 = self.submit(a, self.students[2], make_docx(intro1[:0] + ["Aim: patterns and factorials."], code=CODE_OTHER), "lab3.docx")
        self.run_checks()
        m = self.pair(s1, s2)
        self.assertIsNotNone(m)
        self.assertIn("code", m.reasons)
        self.assertGreaterEqual(m.code_score, 60)
        self.assertTrue(any(p["kind"] == "code" for p in m.passages))
        self.assertIsNone(self.pair(s1, s3))
        self.assertIsNone(self.pair(s2, s3))

    def test_template_code_not_flagged(self):
        a = self.practical()
        f = upload(make_docx(["Starter code: complete the main function."], code=CODE_A), "starter.docx")
        data, ext, sha = services.read_upload(f, ["docx", "pdf"])
        services.save_template(a, f, data, ext, sha, self.faculty)
        s1 = self.submit(a, self.students[0], make_docx(["My answer uses the given starter code."], code=CODE_A + CODE_OTHER[1:]), "a.docx")
        s2 = self.submit(a, self.students[1], make_docx(["I extended the provided program."], code=CODE_B_RENAMED + CODE_THIRD[2:]), "b.docx")
        self.run_checks()
        self.assertIsNone(self.pair(s1, s2))
        # Control: the same two files in a practical without the starter file are flagged.
        b = self.practical(code="CDEFGH")
        t1 = self.submit(b, self.students[0], make_docx(["My answer uses the given starter code."], code=CODE_A + CODE_OTHER[1:]), "a.docx")
        t2 = self.submit(b, self.students[1], make_docx(["I extended the provided program."], code=CODE_B_RENAMED + CODE_THIRD[2:]), "b.docx")
        self.run_checks()
        self.assertIn("code", self.pair(t1, t2).reasons)

    def _common_code_set(self, a):
        own = [CODE_A, CODE_OTHER, CODE_THIRD, CODE_A[:9], CODE_OTHER[:6]]
        intros = [ESSAY_B[0], ESSAY_C[0], ESSAY_D[0], ESSAY_E[0], ESSAY_A[0]]
        for student, body, intro in zip(self.students, own, intros):
            # Everybody uses the same swap/bubble-sort helper: expected, not copying.
            self.submit(a, student, make_docx([intro], code=CODE_COMMON + body[1:]), "lab.docx")
        self.run_checks()
        return self.flagged_pairs(a)

    def test_common_code_flagged_without_the_discount(self):
        from unittest import mock

        with mock.patch("uploaddesk.similarity.COMMON_MIN_SUBMISSIONS", 99):
            flagged = self._common_code_set(self.practical())
        self.assertIn(frozenset(("R001", "R002")), flagged)  # control: the helper alone would flag everyone

    def test_common_code_in_many_submissions_not_flagged(self):
        flagged = self._common_code_set(self.practical())
        # Students 1 and 4 share real code (CODE_A's first lines); nothing else may be flagged.
        self.assertNotIn(frozenset(("R002", "R003")), flagged)
        self.assertNotIn(frozenset(("R001", "R002")), flagged)
        common_only = {frozenset(p) for p in flagged} - {frozenset(("R001", "R004")), frozenset(("R002", "R005"))}
        self.assertEqual(common_only, set())

    def test_short_standard_calls_not_flagged(self):
        a = self.practical()
        boiler1 = ["#include <stdio.h>", "int main() {", '    printf("Enter a number: ");', "    int n;", '    scanf("%d", &n);', "    return 0;", "}"]
        boiler2 = ["#include <stdio.h>", "int main() {", '    printf("Value?");', "    int x;", '    scanf("%d", &x);', '    printf("%d", x * x);', "    return 0;", "}"]
        s1 = self.submit(a, self.students[0], make_docx([ESSAY_B[0]], code=boiler1), "a.docx")
        s2 = self.submit(a, self.students[1], make_docx([ESSAY_C[0]], code=boiler2), "b.docx")
        self.run_checks()
        self.assertIsNone(self.pair(s1, s2))
        # Control: counting every shared run, however short, would flag this pair.
        from unittest import mock

        with mock.patch("uploaddesk.similarity.CODE_MIN_RUN", 0):
            jobs.enqueue(a, CheckJob.Kind.RECHECK)
            self.run_checks()
        self.assertIn("code", self.pair(s1, s2).reasons)


@override_settings(UPLOADDESK_EMBEDDING="lexical")
class JobTests(SimilarityMixin, UploadDeskTestCase):
    def test_upload_queues_a_job_and_progress_reports_it(self):
        a = self.make_assignment()
        self.submit(a, self.students[0], make_docx(ESSAY_A), "a.docx")
        self.submit(a, self.students[1], make_docx(ESSAY_B), "b.docx")
        self.assertEqual(CheckJob.objects.filter(status=CheckJob.Status.QUEUED).count(), 2)
        self.assertTrue(jobs.progress_for(a)["busy"])
        self.run_checks()
        p = jobs.progress_for(a)
        self.assertFalse(p["busy"])
        self.assertEqual(p["last"]["status"], "done")
        self.assertEqual(Submission.objects.filter(check_status=Submission.Check.DONE).count(), 2)

    def test_final_recheck_queued_once_after_close(self):
        from datetime import timedelta

        from django.utils import timezone

        a = self.make_assignment()
        self.submit(a, self.students[0], make_docx(ESSAY_A), "a.docx")
        self.submit(a, self.students[1], make_docx(ESSAY_A), "b.docx")
        self.run_checks()
        later = timezone.now() + timedelta(hours=3)
        self.assertEqual(jobs.queue_final_checks(now=later), 1)
        self.assertEqual(jobs.queue_final_checks(now=later), 0)
        self.assertEqual(CheckJob.objects.filter(kind=CheckJob.Kind.RECHECK, status=CheckJob.Status.QUEUED).count(), 1)
        self.run_checks()
        self.assertEqual(len(self.flagged_pairs(a)), 1)

    def test_failed_job_is_retried_then_marked_failed(self):
        from unittest import mock

        a = self.make_assignment()
        s = self.submit(a, self.students[0], make_docx(ESSAY_A), "a.docx")
        with mock.patch("uploaddesk.similarity.run_check", side_effect=RuntimeError("boom")):
            self.run_checks()
        job = CheckJob.objects.get()
        self.assertEqual(job.status, CheckJob.Status.FAILED)
        self.assertEqual(job.tries, jobs.MAX_TRIES)
        s.refresh_from_db()
        self.assertEqual(s.check_status, Submission.Check.FAILED)
