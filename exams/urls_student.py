from django.urls import path

from . import views_student as v

urlpatterns = [
    path("", v.signin_page, name="exam_signin"),
    path("signout/", v.signout, name="exam_signout"),
    path("home/", v.student_home, name="exam_home"),
    path("home/results/<int:attempt_pk>/", v.past_result, name="exam_past_result"),
    path("write/", v.write_page, name="exam_write"),
    path("done/", v.done_page, name="exam_done"),
    path("locked/", v.locked_page, name="exam_locked"),
    path("result/", v.result_page, name="exam_result"),
    path("api/signin/", v.signin_api, name="exam_api_signin"),
    path("api/signin/attest/", v.signin_attest, name="exam_api_signin_attest"),
    path("api/state/", v.api_state, name="exam_api_state"),
    path("api/q/<int:position>/", v.api_question, name="exam_api_question"),
    path("api/answer/", v.api_answer, name="exam_api_answer"),
    path("api/violation/", v.api_violation, name="exam_api_violation"),
    path("api/mark/", v.api_mark, name="exam_api_mark"),
    path("api/attest/nonce/", v.api_attest_nonce, name="exam_api_attest_nonce"),
    path("api/attest/", v.api_attest, name="exam_api_attest"),
    path("api/submit/", v.api_submit, name="exam_api_submit"),
    path("api/ack/", v.api_ack, name="exam_api_ack"),
    path("api/recover/", v.api_recover, name="exam_api_recover"),
    path("api/proctor/", v.api_proctor, name="exam_api_proctor"),
    path("api/snapshot/", v.api_snapshot, name="exam_api_snapshot"),
]
