from django.urls import path
from . import views, course_views, app_manager_views, exam_officer_views, bursar_views, registrar_views, provost_views


app_name = 'accounts'

urlpatterns = [
    path('logout/', views.logout_user, name='logout'),
    path('student-profile/', views.student_profile, name='student_profile'),
    path('staff-profile/', views.staff_profile, name='staff_profile'),
    path('edit-student-profile/', views.edit_student_profile, name='edit_student_profile'),
    path('change-password/', views.change_password, name='change_password'),
    path('edit-staff-profile/', views.edit_staff_profile, name='edit_staff_profile'),
    path('create-course/', course_views.create_course, name='create_course'),
    path('manage-courses/', course_views.manage_courses, name='manage_courses'),
    path('register-courses/', course_views.register_courses, name='register_courses'),
    path('registered-courses/', course_views.view_registered_courses, name='view_registered_courses'),
    path('student/courses/', views.student_courses, name='student_courses'),  # Ensure this line is present
    path('student/results/', views.student_results, name='student_results'),
    path('student/results/unlock/', views.unlock_student_results, name='unlock_student_results'),
    path('department-students/', views.department_students, name='department_students'),
    path('create-student/', views.create_student, name='create_student'),
    path('student/<int:student_id>/', views.student_detail, name='student_detail'),
    path('school-fees/', views.school_fees, name='school_fees'),
    path('initiate-payment/', views.initiate_payment, name='initiate_payment'),
    path('initiate-other-fee-payment/', views.initiate_other_fee_payment, name='initiate_other_fee_payment'),
    path('verify-payment/<path:reference>/', views.verify_payment, name='verify_payment'),
    path('payment-receipt/<int:payment_id>/', views.payment_receipt, name='payment_receipt'),
    #path('student-dashboard/', views.student_dashboard, name='student_dashboard'),
    path('student-attendance/', views.student_attendance, name='student_attendance'),
    # path('login/', views, name='login'),

    # Application Manager URLs
    path('app-manager/dashboard/', app_manager_views.app_manager_dashboard, name='app_manager_dashboard'),
    path('app-manager/applicants/', app_manager_views.applicants_list, name='app_manager_applicants_list'),
    path('app-manager/applicants/<int:applicant_id>/', app_manager_views.applicant_detail, name='app_manager_applicant_detail'),
    path('app-manager/applicants/<int:applicant_id>/make-student/', app_manager_views.app_manager_convert_applicant, name='app_manager_convert_applicant'),
    path('app-manager/documents/', app_manager_views.app_manager_documents, name='app_manager_documents'),
    path('provost/dashboard/', provost_views.provost_dashboard, name='provost_dashboard'),
    path('provost/students/', provost_views.provost_students, name='provost_students'),
    path('provost/students/<int:pk>/', provost_views.provost_student, name='provost_student'),
    path('provost/results/', provost_views.provost_results, name='provost_results'),
    path('provost/gpa/', provost_views.provost_gpa, name='provost_gpa'),
    path('app-manager/payments/', registrar_views.registrar_payments, name='registrar_payments'),
    path('app-manager/students/', registrar_views.registrar_students, name='registrar_students'),
    path('app-manager/results/', registrar_views.registrar_results, name='registrar_results'),
    path('app-manager/gpa/', registrar_views.registrar_gpa, name='registrar_gpa'),
    path('app-manager/staff/', registrar_views.registrar_staff, name='registrar_staff'),
    path('app-manager/staff/new/', registrar_views.registrar_create_staff, name='registrar_create_staff'),
    path('app-manager/staff/head/', registrar_views.registrar_set_head, name='registrar_set_head'),
    path('app-manager/merit-list/', app_manager_views.app_manager_merit_list, name='app_manager_merit_list'),
    path('app-manager/communicate/', app_manager_views.app_manager_communicate, name='app_manager_communicate'),

    # Exam Officer URLs
    path('exam-officer/dashboard/', exam_officer_views.exam_officer_dashboard, name='exam_officer_dashboard'),
    path('exam-officer/select-course/', exam_officer_views.select_course, name='exam_officer_select_course'),
    path('exam-officer/upload-results/<int:course_id>/', exam_officer_views.upload_results, name='exam_officer_upload_results'),
    path('exam-officer/student-gpas/', exam_officer_views.view_student_gpas, name='exam_officer_student_gpas'),
    path('exam-officer/results-sheet/', exam_officer_views.department_results_sheet, name='exam_officer_results_sheet'),
    path('exam-officer/staff/', exam_officer_views.manage_staff, name='exam_officer_manage_staff'),
    path('exam-officer/staff/<int:staff_id>/assign/', exam_officer_views.assign_staff_course, name='exam_officer_assign_staff_course'),
    path('exam-officer/staff/<int:staff_id>/unassign/<int:assignment_id>/', exam_officer_views.unassign_staff_course, name='exam_officer_unassign_staff_course'),
    path('exam-officer/staff/<int:staff_id>/toggle-lock/', exam_officer_views.toggle_staff_lock, name='exam_officer_toggle_staff_lock'),
    path('exam-officer/create-student/', exam_officer_views.create_student, name='exam_officer_create_student'),
    path('exam-officer/students/', exam_officer_views.student_list, name='exam_officer_students'),
    path('exam-officer/outstanding-courses/', exam_officer_views.outstanding_courses, name='exam_officer_outstanding_courses'),
    path('exam-officer/students/<int:student_id>/edit/', exam_officer_views.edit_student, name='exam_officer_edit_student'),
    path('exam-officer/result-codes/', exam_officer_views.result_codes, name='exam_officer_result_codes'),
    path('exam-officer/result-codes/generate/', exam_officer_views.generate_result_codes, name='exam_officer_generate_result_codes'),
    path('exam-officer/result-codes/student/<int:student_id>/', exam_officer_views.generate_student_result_code, name='exam_officer_generate_student_result_code'),
    path('exam-officer/result-codes/print/', exam_officer_views.print_result_codes, name='exam_officer_print_result_codes'),

    # Staff Result Upload URLs (courses assigned by an exam officer)
    path('result-courses/', course_views.staff_result_courses, name='staff_result_courses'),
    path('result-courses/<int:course_id>/', course_views.staff_upload_result, name='staff_upload_result'),

    # Bursar URLs
    path('bursar/dashboard/', bursar_views.bursar_dashboard, name='bursar_dashboard'),
    path('bursar/payments/', bursar_views.bursar_payments, name='bursar_payments'),
    path('bursar/application-fees/', bursar_views.bursar_application_fees, name='bursar_application_fees'),
    path('bursar/fee-structure/', bursar_views.bursar_fee_structure, name='bursar_fee_structure'),
    path('bursar/other-fees/', bursar_views.bursar_other_fees, name='bursar_other_fees'),
    path('bursar/staff-salaries/', bursar_views.bursar_staff_salaries, name='bursar_staff_salaries'),
    path('bursar/payroll/', bursar_views.bursar_payroll, name='bursar_payroll'),
    path('bursar/other-fees/<int:fee_id>/delete/', bursar_views.bursar_delete_other_fee, name='bursar_delete_other_fee'),
    path('bursar/fee-structure/<int:fee_id>/delete/', bursar_views.bursar_delete_fee_structure, name='bursar_delete_fee_structure'),
]