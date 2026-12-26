import datetime
import json
from datetime import timedelta
from decimal import Decimal

from django.db import connection
from django.test import TestCase, override_settings
from django.test.utils import CaptureQueriesContext
from django.urls import reverse

from django.utils import timezone

from .models import (
    ApplicationActivity, AcademicSession, Course, CourseOffering, CourseRegistration, CourseStaffAssignment, Department, PaymentTransaction, ExamOfficerProfile, Faculty, Level, Result,
    BursarProfile, ResultAccessCode, SemesterGPA, StaffProfile, StudentProfile, User,
    StaffSalary, SalaryPayment,
)
from .result_utils import recalculate_gpas

RESULTS_URL = reverse('accounts:student_results')


def make_session(name, start_year, active=False, session_type='regular'):
    return AcademicSession.objects.create(
        name=name, start_year=start_year, end_year=start_year + 1, is_active=active, session_type=session_type,
        start_date=datetime.date(start_year, 10, 1), end_date=datetime.date(start_year + 1, 9, 30),
        registration_deadline=datetime.date(start_year, 11, 1),
    )


class StudentResultsTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.faculty = Faculty.objects.create(name='Faculty of Education', short_name='EDU', programme_type='nce')
        cls.dept = Department.objects.create(faculty=cls.faculty, name='Business Education', short_name='BED')
        cls.s1 = make_session('2024/2025', 2024)
        cls.s2 = make_session('2025/2026', 2025, active=True)
        cls.nce1, _ = Level.objects.get_or_create(name='NCE1', defaults={'display_name': 'NCE 1', 'order': 3, 'programme_type': 'nce'})
        cls.nce2, _ = Level.objects.get_or_create(name='NCE2', defaults={'display_name': 'NCE 2', 'order': 4, 'programme_type': 'nce'})
        cls.nd1, _ = Level.objects.get_or_create(name='ND1', defaults={'display_name': 'ND 1', 'order': 1, 'programme_type': 'nd'})
        cls.student = cls.make_student('LCE/NCE/BED/24/0001', 'Amina', 'Danjuma', 'nce', cls.nce2)

    @classmethod
    def make_student(cls, id_number, first, last, programme_type, level):
        user = User.objects.create_user(
            username=id_number, password='Test12345!', user_type='student', first_name=first, last_name=last,
            id_number=id_number, is_verified=True,
        )
        StudentProfile.objects.update_or_create(user=user, defaults=dict(
            programme_type=programme_type, gender='F', faculty=cls.faculty, department=cls.dept, program=programme_type,
            admission_year='2024', current_level=level, current_session=cls.s2,
            state_of_origin='Taraba', local_government='Jalingo',
        ))
        return StudentProfile.objects.get(user=user)

    def add_result(self, student, code, units, test, exam, session, semester, level):
        course, _ = Course.objects.get_or_create(
            code=code, defaults=dict(title=f'{code} title', credits=units, semester=semester, academic_session=session),
        )
        return Result.objects.create(
            student=student, course=course, academic_session=session, semester=semester, level=level,
            test_score=Decimal(test), exam_score=Decimal(exam),
        )

    def setUp(self):
        from django.core.cache import cache
        cache.clear()

    def unlock(self, student, *sessions):
        """Log in as the student and enter each session's code, as they would before viewing."""
        self.client.force_login(student.user)
        for session in sessions:
            access, _ = ResultAccessCode.objects.get_or_create(student=student, academic_session=session)
            self.client.post(reverse('accounts:unlock_student_results'), {'code': access.code})

    def seed_three_semesters(self):
        for code, u, t, e in [('BED111', 2, 18, 55), ('GSE111', 2, 20, 48), ('EDU111', 2, 12, 30)]:
            self.add_result(self.student, code, u, t, e, self.s1, 'first', self.nce1)
        for code, u, t, e in [('BED121', 3, 25, 50), ('GSE121', 2, 15, 30), ('EDU121', 2, 22, 41)]:
            self.add_result(self.student, code, u, t, e, self.s1, 'second', self.nce1)
        for code, u, t, e in [('BED211', 3, 28, 62), ('BED212', 2, 10, 25)]:
            self.add_result(self.student, code, u, t, e, self.s2, 'first', self.nce2)

    # --- access control ---

    def test_anonymous_redirected_to_login(self):
        response = self.client.get(RESULTS_URL)
        self.assertEqual(response.status_code, 302)

    def test_staff_redirected_away(self):
        staff = User.objects.create_user(username='staff1', password='x', user_type='staff', is_verified=True)
        self.client.force_login(staff)
        response = self.client.get(RESULTS_URL)
        self.assertRedirects(response, reverse('dashboard:staff_dashboard'), fetch_redirect_response=False)

    def test_student_without_profile_does_not_crash(self):
        user = User.objects.create_user(username='orphan', password='x', user_type='student', id_number='LCE/X/1', is_verified=True)
        StudentProfile.objects.filter(user=user).delete()
        self.client.force_login(user)
        response = self.client.get(RESULTS_URL)
        self.assertRedirects(response, reverse('dashboard:student_dashboard'), fetch_redirect_response=False)

    def test_student_only_sees_own_results(self):
        self.seed_three_semesters()
        other = self.make_student('LCE/NCE/BED/25/0002', 'Musa', 'Bello', 'nce', self.nce1)
        self.client.force_login(other.user)
        response = self.client.get(RESULTS_URL)
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'No results yet')
        self.assertNotContains(response, 'BED111')
        self.assertNotContains(response, 'window.print()')

    # --- calculations ---

    def test_gpa_cgpa_and_ordering(self):
        self.seed_three_semesters()
        self.unlock(self.student, self.s1, self.s2)
        response = self.client.get(RESULTS_URL)
        self.assertEqual(response.status_code, 200)
        ctx = response.context
        self.assertEqual([s['gpa'] for s in ctx['semesters']], [3.33, 3.86, 3.0])
        self.assertEqual([s['cgpa'] for s in ctx['semesters']], [3.33, 3.62, 3.44])
        self.assertEqual([s['credits'] for s in ctx['semesters']], [6, 7, 5])
        self.assertEqual(ctx['overall_cgpa'], 3.44)
        self.assertEqual(ctx['total_credits'], 18)
        self.assertEqual(ctx['total_courses'], 8)
        self.assertEqual(ctx['classification'], 'Second Class (Lower)')
        self.assertEqual(ctx['scale'], '5.00')
        self.assertContains(response, 'out of 5.00')

    def test_overall_cgpa_matches_exam_officer_records(self):
        self.seed_three_semesters()
        for course in Course.objects.all():
            recalculate_gpas(course, course.academic_session)
        officer_gpas = {
            (g.academic_session_id, g.semester): float(g.gpa)
            for g in SemesterGPA.objects.filter(student=self.student)
        }
        latest_officer_cgpa = float(
            SemesterGPA.objects.filter(student=self.student, academic_session=self.s2).get().cgpa
        )
        self.unlock(self.student, self.s1, self.s2)
        ctx = self.client.get(RESULTS_URL).context
        page_gpas = {(s['session'].id, 'first' if 'First' in s['semester'] else 'second'): s['gpa'] for s in ctx['semesters']}
        self.assertEqual(page_gpas, officer_gpas)
        self.assertEqual(ctx['overall_cgpa'], latest_officer_cgpa)

    def test_nd_student_uses_4_point_scale(self):
        nd = self.make_student('LCE/ND/BED/24/0003', 'Ibrahim', 'Yusuf', 'nd', self.nd1)
        self.add_result(nd, 'NDB101', 3, 30, 42, self.s2, 'first', self.nd1)  # 72 -> AB 3.5
        self.add_result(nd, 'NDB102', 2, 35, 45, self.s2, 'first', self.nd1)  # 80 -> A 4.0
        self.unlock(nd, self.s2)
        response = self.client.get(RESULTS_URL)
        ctx = response.context
        self.assertEqual(ctx['scale'], '4.00')
        self.assertEqual(ctx['overall_cgpa'], 3.7)  # (10.5 + 8) / 5
        self.assertEqual(ctx['classification'], 'Distinction')
        self.assertContains(response, '>AB<')
        self.assertContains(response, 'out of 4.00')

    def test_zero_unit_course_does_not_divide_by_zero(self):
        self.add_result(self.student, 'SIWES0', 0, 20, 50, self.s2, 'first', self.nce2)
        self.unlock(self.student, self.s2)
        response = self.client.get(RESULTS_URL)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.context['overall_cgpa'], 0.0)
        self.assertEqual(response.context['semesters'][0]['gpa'], 0.0)

    def test_two_sessions_with_same_start_year(self):
        summer = make_session('2024/2025 Summer', 2024, session_type='summer')
        self.add_result(self.student, 'AAA101', 2, 20, 50, self.s1, 'first', self.nce1)
        self.add_result(self.student, 'BBB101', 2, 20, 50, summer, 'first', self.nce1)
        self.unlock(self.student, self.s1, summer)
        response = self.client.get(RESULTS_URL)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(len(response.context['semesters']), 2)

    def test_names_are_html_escaped(self):
        user = self.student.user
        user.first_name = '<script>alert(1)</script>'
        user.save()
        self.seed_three_semesters()
        self.client.force_login(user)
        response = self.client.get(RESULTS_URL)
        self.assertNotContains(response, '<script>alert(1)</script>')
        self.assertContains(response, '&lt;SCRIPT&gt;')

    # --- production safety ---

    @override_settings(DEBUG=False)
    def test_renders_with_debug_off(self):
        self.seed_three_semesters()
        self.unlock(self.student, self.s1)
        response = self.client.get(RESULTS_URL)
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'BED111')

    def test_query_count_does_not_grow_with_results(self):
        self.add_result(self.student, 'ONE101', 2, 20, 50, self.s1, 'first', self.nce1)
        self.unlock(self.student, self.s1, self.s2)
        with CaptureQueriesContext(connection) as few:
            self.client.get(RESULTS_URL)
        for i in range(40):
            self.add_result(self.student, f'MNY{i:03d}', 2, 20, 50,
                            self.s1 if i % 2 else self.s2, 'first' if i % 3 else 'second', self.nce1)
        self.unlock(self.student, self.s1, self.s2)
        with CaptureQueriesContext(connection) as many:
            self.client.get(RESULTS_URL)
        self.assertEqual(len(few), len(many))

    def test_real_login_form_then_results(self):
        self.seed_three_semesters()
        self.client.post(reverse('student_login'), {'username': 'LCE/NCE/BED/24/0001', 'password': 'Test12345!'})
        response = self.client.get(RESULTS_URL)
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'AMINA DANJUMA')

    def test_existing_student_pages_still_render_with_new_sidebar_link(self):
        self.client.force_login(self.student.user)
        for name in ['dashboard:student_dashboard', 'accounts:student_courses', 'accounts:school_fees',
                     'accounts:change_password', 'accounts:student_profile', 'accounts:view_registered_courses',
                     'accounts:register_courses']:
            with self.subTest(page=name):
                response = self.client.get(reverse(name))
                self.assertLess(response.status_code, 500)


FAST_HASHERS = ['django.contrib.auth.hashers.MD5PasswordHasher']


@override_settings(PASSWORD_HASHERS=FAST_HASHERS)
class StudentPasswordResetAdminTests(TestCase):
    changelist = reverse('admin:accounts_user_changelist')
    progress = reverse('admin:accounts_user_reset_passwords_progress')

    @classmethod
    def setUpTestData(cls):
        cls.admin = User.objects.create_superuser(username='boss', password='AdminPass123!', email='b@x.com')
        cls.students = [
            User.objects.create_user(username=f'stu{i}', password='OldPass123!', user_type='student',
                                     id_number=f'LCE/NCE/BED/24/{i:04d}', is_verified=True)
            for i in range(95)
        ]
        cls.no_id = User.objects.create_user(username='noid', password='OldPass123!', user_type='student', is_verified=True)
        User.objects.filter(pk=cls.no_id.pk).update(id_number=None)
        cls.staff = User.objects.create_user(username='staffer', password='StaffPass123!', user_type='staff', is_verified=True)

    def setUp(self):
        self.client.force_login(self.admin)

    def post_action(self, ids, **extra):
        data = {'action': 'reset_student_passwords', 'index': 0, '_selected_action': ids, **extra}
        return self.client.post(self.changelist, data)

    def hidden_fields(self, response):
        import re
        return re.findall(r'<input type="hidden" name="([^"]+)" value="([^"]*)"', response.content.decode())

    def confirm_from_page(self, response, url=None, **choice):
        data = {}
        for name, value in self.hidden_fields(response):
            data.setdefault(name, []).append(value)
        data.update(choice)
        return self.client.post(url or self.changelist, data)

    def run_progress(self, response):
        hops = 0
        while response.status_code == 200 and b'Resetting passwords' in response.content or response.status_code == 302 and response.url == self.progress:
            response = self.client.get(self.progress)
            hops += 1
            self.assertLess(hops, 100)
        return response, hops

    def test_confirmation_page_counts(self):
        response = self.post_action([self.students[0].pk, self.staff.pk, self.no_id.pk])
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, '<strong>2 students</strong>', html=False)
        self.assertContains(response, '1 selected account is not a student')
        self.assertContains(response, '1 selected student has no ID number')
        self.assertEqual(User.objects.get(pk=self.students[0].pk).check_password('OldPass123!'), True)

    def test_universal_password(self):
        page = self.post_action([s.pk for s in self.students[:3]] + [self.staff.pk])
        response = self.confirm_from_page(page, mode='universal', universal_password='lakeview2026')
        self.assertRedirects(response, self.changelist, fetch_redirect_response=False)
        for s in self.students[:3]:
            self.assertTrue(User.objects.get(pk=s.pk).check_password('lakeview2026'))
        self.assertTrue(User.objects.get(pk=self.students[3].pk).check_password('OldPass123!'))
        self.assertTrue(User.objects.get(pk=self.staff.pk).check_password('StaffPass123!'))
        from django.contrib.admin.models import LogEntry
        self.assertEqual(LogEntry.objects.filter(object_id=str(self.students[0].pk)).count(), 1)
        self.assertFalse(LogEntry.objects.filter(change_message__contains='lakeview2026').exists())

    def test_weak_universal_password_rejected(self):
        page = self.post_action([self.students[0].pk])
        response = self.confirm_from_page(page, mode='universal', universal_password='123')
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'errorlist')
        self.assertTrue(User.objects.get(pk=self.students[0].pk).check_password('OldPass123!'))

    def test_universal_mode_requires_password(self):
        page = self.post_action([self.students[0].pk])
        response = self.confirm_from_page(page, mode='universal', universal_password='')
        self.assertContains(response, 'Enter the password')
        self.assertTrue(User.objects.get(pk=self.students[0].pk).check_password('OldPass123!'))

    def test_id_number_mode_in_batches(self):
        ids = [s.pk for s in self.students] + [self.no_id.pk, self.staff.pk]
        page = self.post_action(ids)
        response = self.confirm_from_page(page, mode='id_number')
        self.assertRedirects(response, self.progress, fetch_redirect_response=False)
        response, hops = self.run_progress(response)
        self.assertEqual(hops, 3)  # 95 students / 40 per batch
        self.assertRedirects(response, self.changelist, fetch_redirect_response=False)
        for s in self.students:
            self.assertTrue(User.objects.get(pk=s.pk).check_password(s.id_number), s.username)
        self.assertTrue(User.objects.get(pk=self.no_id.pk).check_password('OldPass123!'))
        self.assertTrue(User.objects.get(pk=self.staff.pk).check_password('StaffPass123!'))
        messages_text = [str(m) for m in self.client.get(self.changelist).context['messages']]
        self.assertIn("Reset 95 student password(s) to each student's ID number.", messages_text)
        self.assertIn('Skipped 1 student(s) with no ID number.', messages_text)
        self.assertIn('Skipped 1 selected account(s) that are not students.', messages_text)

    def test_select_all_across_pages(self):
        page = self.client.post(self.changelist + '?user_type__exact=student', {
            'action': 'reset_student_passwords', 'index': 0, 'select_across': '1',
            '_selected_action': [self.students[0].pk],
        })
        self.assertContains(page, '<strong>96 students</strong>', html=False)
        response = self.confirm_from_page(page, url=self.changelist + '?user_type__exact=student',
                                          mode='universal', universal_password='lakeview2026')
        self.assertEqual(response.status_code, 302)
        self.assertEqual(User.objects.filter(user_type='student').count(), 96)
        for u in User.objects.filter(user_type='student'):
            self.assertTrue(u.check_password('lakeview2026'), u.username)
        self.assertTrue(User.objects.get(pk=self.staff.pk).check_password('StaffPass123!'))

    def test_student_can_log_in_with_id_after_reset(self):
        page = self.post_action([self.students[5].pk])
        response, _ = self.run_progress(self.confirm_from_page(page, mode='id_number'))
        student_client = self.client_class()
        student_client.post(reverse('student_login'), {'username': 'LCE/NCE/BED/24/0005', 'password': 'LCE/NCE/BED/24/0005'})
        self.assertEqual(student_client.get(RESULTS_URL).status_code, 200)

    def test_logged_in_student_is_signed_out_after_reset(self):
        student_client = self.client_class()
        student_client.force_login(self.students[7])
        self.assertIn('_auth_user_id', student_client.session)
        page = self.post_action([self.students[7].pk])
        self.confirm_from_page(page, mode='universal', universal_password='lakeview2026')
        self.assertEqual(student_client.get(RESULTS_URL).status_code, 302)

    def test_non_superuser_staff_cannot_use_it(self):
        from django.contrib.auth.models import Permission
        helper = User.objects.create_user(username='helper', password='x', user_type='staff', is_staff=True)
        helper.user_permissions.add(*Permission.objects.filter(codename__in=['view_user', 'change_user']))
        self.client.force_login(helper)
        response = self.client.get(self.changelist)
        self.assertNotContains(response, 'reset_student_passwords')
        self.assertEqual(self.client.get(self.progress).status_code, 403)
        self.post_action([self.students[0].pk])
        self.assertTrue(User.objects.get(pk=self.students[0].pk).check_password('OldPass123!'))

    def test_progress_url_without_queue_just_returns(self):
        self.assertRedirects(self.client.get(self.progress), self.changelist, fetch_redirect_response=False)


@override_settings(PASSWORD_HASHERS=FAST_HASHERS)
class StudentPasswordResetAtScaleTests(StudentPasswordResetAdminTests.__base__):
    changelist = StudentPasswordResetAdminTests.changelist
    progress = StudentPasswordResetAdminTests.progress
    hidden_fields = StudentPasswordResetAdminTests.hidden_fields
    confirm_from_page = StudentPasswordResetAdminTests.confirm_from_page
    run_progress = StudentPasswordResetAdminTests.run_progress
    COUNT = 1200

    @classmethod
    def setUpTestData(cls):
        from django.contrib.auth.hashers import make_password
        cls.admin = User.objects.create_superuser(username='boss', password='AdminPass123!', email='b@x.com')
        old = make_password('OldPass123!')
        User.objects.bulk_create([
            User(username=f'bulk{i}', password=old, user_type='student', id_number=f'LCE/ND/CMP/24/{i:05d}', is_verified=True)
            for i in range(cls.COUNT)
        ])
        cls.staff = User.objects.create_user(username='staffer', password='StaffPass123!', user_type='staff', is_verified=True)

    def setUp(self):
        self.client.force_login(self.admin)

    def select_all_students(self):
        first_page = list(User.objects.filter(user_type='student').order_by('username').values_list('pk', flat=True)[:100])
        page = self.client.post(self.changelist + '?user_type__exact=student', {
            'action': 'reset_student_passwords', 'index': 0, 'select_across': '1', '_selected_action': first_page,
        })
        self.assertContains(page, f'<strong>{self.COUNT} students</strong>', html=False)
        self.assertLess(len(self.hidden_fields(page)), 200)  # Django rejects forms with more than 1000 fields
        return page

    def test_shared_password_for_1200_students(self):
        page = self.select_all_students()
        response = self.confirm_from_page(page, url=self.changelist + '?user_type__exact=student',
                                          mode='universal', universal_password='lakeview2026')
        self.assertEqual(response.status_code, 302)
        self.assertEqual(User.objects.filter(user_type='student').count(), self.COUNT)
        hashes = set(User.objects.filter(user_type='student').values_list('password', flat=True))
        self.assertEqual(len(hashes), 1)
        self.assertTrue(User.objects.filter(user_type='student').first().check_password('lakeview2026'))
        self.assertTrue(User.objects.get(pk=self.staff.pk).check_password('StaffPass123!'))

    def test_id_numbers_for_1200_students(self):
        page = self.select_all_students()
        response = self.confirm_from_page(page, url=self.changelist + '?user_type__exact=student', mode='id_number')
        response, hops = self.run_progress(response)
        self.assertEqual(hops, 30)  # 1200 / 40
        wrong = [u.username for u in User.objects.filter(user_type='student') if not u.check_password(u.id_number)]
        self.assertEqual(wrong, [])


class LoginErrorMessageTests(TestCase):
    """Browsers submit login forms as application/x-www-form-urlencoded; errors must come back
    as the login page with a toast, never a raw JSON body."""

    @classmethod
    def setUpTestData(cls):
        cls.student = User.objects.create_user(username='LCE/NCE/BED/24/0100', id_number='LCE/NCE/BED/24/0100',
                                               password='StudentPass1!', user_type='student', is_verified=True)
        cls.unverified = User.objects.create_user(username='LCE/NCE/BED/24/0101', id_number='LCE/NCE/BED/24/0101',
                                                  password='StudentPass1!', user_type='student', is_verified=False)
        cls.staff = User.objects.create_user(username='staffjoe', password='StaffPass1!', user_type='staff', is_verified=True)

    def setUp(self):
        from django.core.cache import cache
        cache.clear()

    def browser_post(self, url_name, username, password, follow=False):
        from urllib.parse import urlencode
        return self.client.post(reverse(url_name), urlencode({'username': username, 'password': password}),
                                content_type='application/x-www-form-urlencoded', follow=follow)

    def assert_login_page_with_toast(self, response, text):
        self.assertEqual(response.status_code, 200)
        self.assertTrue(response['Content-Type'].startswith('text/html'))
        self.assertNotIn(b'{"error"', response.content)
        self.assertContains(response, 'new Noty(')
        self.assertContains(response, text)

    def test_student_wrong_password(self):
        response = self.browser_post('student_login', 'LCE/NCE/BED/24/0100', 'wrong')
        self.assert_login_page_with_toast(response, 'Invalid ID number or password.')
        self.assertNotIn('_auth_user_id', self.client.session)

    def test_student_unknown_id(self):
        response = self.browser_post('student_login', 'LCE/NOPE/1', 'wrong')
        self.assert_login_page_with_toast(response, 'Invalid ID number or password.')

    def test_student_unverified(self):
        response = self.browser_post('student_login', 'LCE/NCE/BED/24/0101', 'StudentPass1!')
        self.assert_login_page_with_toast(response, 'Your account is not verified')
        self.assertNotIn('_auth_user_id', self.client.session)

    def test_staff_on_student_page(self):
        response = self.browser_post('student_login', 'staffjoe', 'StaffPass1!')
        self.assert_login_page_with_toast(response, 'Only students are allowed to log in here.')
        self.assertNotIn('_auth_user_id', self.client.session)

    def test_student_correct_login(self):
        response = self.browser_post('student_login', 'LCE/NCE/BED/24/0100', 'StudentPass1!')
        self.assertRedirects(response, reverse('dashboard:student_dashboard'), fetch_redirect_response=False)
        self.assertEqual(self.client.session['_auth_user_id'], str(self.student.pk))

    def test_student_rate_limited(self):
        from unittest import mock
        # The limit counts per clock-aligned minute; pin the clock so the test can't straddle a window.
        with mock.patch('django_ratelimit.core.time.time', return_value=1_800_000_010):
            self._exceed_rate_limit()

    def _exceed_rate_limit(self):
        for _ in range(5):
            self.browser_post('student_login', 'LCE/NCE/BED/24/0100', 'wrong')
        response = self.browser_post('student_login', 'LCE/NCE/BED/24/0100', 'StudentPass1!')
        self.assertEqual(response.status_code, 429)
        self.assertContains(response, 'Too many login attempts', status_code=429)
        self.assertNotIn('_auth_user_id', self.client.session)

    def test_staff_wrong_password(self):
        response = self.browser_post('staff_login', 'staffjoe', 'wrong', follow=True)
        self.assertRedirects(response, reverse('staff_login'))
        self.assert_login_page_with_toast(response, 'Invalid username or password.')

    def test_student_on_staff_page(self):
        response = self.browser_post('staff_login', 'LCE/NCE/BED/24/0100', 'StudentPass1!', follow=True)
        self.assert_login_page_with_toast(response, 'Only staffs are allowed to log in here.')
        self.assertNotIn('_auth_user_id', self.client.session)

    def test_staff_correct_login(self):
        response = self.browser_post('staff_login', 'staffjoe', 'StaffPass1!')
        self.assertRedirects(response, reverse('dashboard:staff_dashboard'), fetch_redirect_response=False)
        self.assertEqual(self.client.session['_auth_user_id'], str(self.staff.pk))


class ResultCodeTests(TestCase):
    make_student = classmethod(StudentResultsTests.make_student.__func__)
    add_result = StudentResultsTests.add_result
    seed_three_semesters = StudentResultsTests.seed_three_semesters
    unlock_url = reverse('accounts:unlock_student_results')
    codes_url = reverse('accounts:exam_officer_result_codes')
    bulk_url = reverse('accounts:exam_officer_generate_result_codes')
    print_url = reverse('accounts:exam_officer_print_result_codes')

    @classmethod
    def setUpTestData(cls):
        StudentResultsTests.setUpTestData.__func__(cls)
        cls.dept2 = Department.objects.create(faculty=cls.faculty, name='Social Studies', short_name='SOS')
        officer_user = User.objects.create_user(username='examnce', password='x', user_type='exam_officer', is_verified=True)
        ExamOfficerProfile.objects.update_or_create(user=officer_user, defaults=dict(staff_id='EXO-1', can_manage_nce=True))
        cls.officer = officer_user
        cls.nd_student = cls.make_student('LCE/ND/BED/25/0009', 'Nd', 'Student', 'nd', cls.nd1)
        cls.other_nce = cls.make_student('LCE/NCE/SOS/25/0010', 'Grace', 'Eze', 'nce', cls.nce1)
        StudentProfile.objects.filter(pk=cls.other_nce.pk).update(department=cls.dept2)

    def setUp(self):
        from django.core.cache import cache
        cache.clear()

    def post_code(self, code):
        return self.client.post(self.unlock_url, {'code': code})

    def code_for(self, student, session, used=False):
        return ResultAccessCode.objects.create(student=student, academic_session=session,
                                               used_at=timezone.now() if used else None)

    # --- code format ---

    def test_code_format_and_uniqueness(self):
        import re
        from .models import generate_result_code, normalize_result_code
        codes = {generate_result_code() for _ in range(3000)}
        self.assertEqual(len(codes), 3000)
        for c in list(codes)[:200]:
            self.assertRegex(c, r'^[A-HJKMNP-Z2-9]{4}-[A-HJKMNP-Z2-9]{4}-[A-HJKMNP-Z2-9]{4}$')
        self.assertEqual(normalize_result_code(' abcd efgh-jkmn '), 'ABCD-EFGH-JKMN')
        self.assertEqual(normalize_result_code('ABCDEFGHJKMN'), 'ABCD-EFGH-JKMN')
        self.assertEqual(normalize_result_code(None), '')

    # --- student side ---

    def test_results_locked_without_code(self):
        self.seed_three_semesters()
        self.client.force_login(self.student.user)
        response = self.client.get(RESULTS_URL)
        self.assertContains(response, 'Results locked')
        self.assertContains(response, '<strong>2024/2025</strong>, <strong>2025/2026</strong>', html=False)
        for code in ['BED111', 'BED211', 'out of 5.00', 'CGPA:', 'window.print()']:
            self.assertNotContains(response, code)
        self.assertIsNone(response.context['overall_cgpa'])

    def test_code_unlocks_only_its_session_and_hides_cgpa_until_all_unlocked(self):
        self.seed_three_semesters()
        access = self.code_for(self.student, self.s1)
        self.client.force_login(self.student.user)
        messy = ' ' + access.code.replace('-', ' ').lower() + ' '
        response = self.post_code(messy)
        self.assertRedirects(response, RESULTS_URL, fetch_redirect_response=False)
        access.refresh_from_db()
        self.assertTrue(access.is_used)
        page = self.client.get(RESULTS_URL)
        self.assertContains(page, '2024/2025 results unlocked.')
        self.assertContains(page, 'BED111')
        self.assertNotContains(page, 'BED211')
        self.assertContains(page, '<strong>2025/2026</strong>', html=False)
        self.assertNotContains(page, 'out of 5.00')
        self.assertNotContains(page, 'CGPA:')
        self.assertContains(page, 'window.print()')

        self.post_code(self.code_for(self.student, self.s2).code)
        page = self.client.get(RESULTS_URL)
        self.assertNotContains(page, 'Results locked')
        self.assertEqual(page.context['overall_cgpa'], 3.44)
        self.assertContains(page, 'BED211')

    def test_wrong_code_rejected(self):
        self.seed_three_semesters()
        self.code_for(self.student, self.s1)
        self.client.force_login(self.student.user)
        self.post_code('AAAA-BBBB-CCCC')
        page = self.client.get(RESULTS_URL)
        self.assertContains(page, 'That result code is not valid')
        self.assertNotContains(page, 'BED111')
        self.assertFalse(ResultAccessCode.objects.filter(used_at__isnull=False).exists())

    def test_another_students_code_does_not_work(self):
        self.seed_three_semesters()
        theirs = self.code_for(self.other_nce, self.s1)
        self.client.force_login(self.student.user)
        self.post_code(theirs.code)
        page = self.client.get(RESULTS_URL)
        self.assertContains(page, 'That result code is not valid')
        theirs.refresh_from_db()
        self.assertFalse(theirs.is_used)

    def test_same_code_works_every_time_and_keeps_first_use_date(self):
        self.seed_three_semesters()
        access = self.code_for(self.student, self.s1, used=True)
        first_used = access.used_at
        self.client.force_login(self.student.user)
        for _ in range(3):
            self.post_code(access.code)
            self.assertContains(self.client.get(RESULTS_URL), 'BED111')
        access.refresh_from_db()
        self.assertEqual(access.used_at, first_used)

    def test_refresh_or_revisit_locks_again(self):
        self.seed_three_semesters()
        access = self.code_for(self.student, self.s1)
        self.client.force_login(self.student.user)
        self.post_code(access.code)
        self.assertContains(self.client.get(RESULTS_URL), 'BED111')
        again = self.client.get(RESULTS_URL)
        self.assertNotContains(again, 'BED111')
        self.assertContains(again, 'Results locked')
        self.client.get(reverse('accounts:student_courses'))
        self.assertNotContains(self.client.get(RESULTS_URL), 'BED111')

    def test_wrong_code_keeps_sessions_just_unlocked(self):
        self.seed_three_semesters()
        access = self.code_for(self.student, self.s1)
        self.client.force_login(self.student.user)
        self.post_code(access.code)
        self.post_code('WRNG-CODE-XXXX')
        page = self.client.get(RESULTS_URL)
        self.assertContains(page, 'That result code is not valid')
        self.assertContains(page, 'BED111')

    def test_unlock_is_per_login_session(self):
        self.seed_three_semesters()
        access = self.code_for(self.student, self.s1)
        self.client.force_login(self.student.user)
        self.post_code(access.code)
        other_browser = self.client_class()
        other_browser.force_login(self.student.user)
        self.assertNotContains(other_browser.get(RESULTS_URL), 'BED111')

    def test_guessing_is_rate_limited(self):
        from unittest import mock
        from django.core.cache import cache
        cache.clear()
        self.seed_three_semesters()
        access = self.code_for(self.student, self.s1)
        self.client.force_login(self.student.user)
        with mock.patch('django_ratelimit.core.time.time', return_value=1_800_000_010):
            for _ in range(30):
                self.post_code('AAAA-BBBB-CCCC')
            self.post_code(access.code)
        access.refresh_from_db()
        self.assertFalse(access.is_used)
        self.assertContains(self.client.get(RESULTS_URL), 'Too many attempts')

    def test_unlock_requires_post_and_student(self):
        self.client.force_login(self.student.user)
        self.assertEqual(self.client.get(self.unlock_url).status_code, 405)
        access = self.code_for(self.student, self.s1)
        self.client.force_login(self.officer)
        self.client.post(self.unlock_url, {'code': access.code})
        access.refresh_from_db()
        self.assertFalse(access.is_used)

    # --- exam officer side ---

    def test_officer_sees_only_assigned_programme_students(self):
        self.client.force_login(self.officer)
        response = self.client.get(self.codes_url)
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'LCE/NCE/BED/24/0001')
        self.assertContains(response, 'LCE/NCE/SOS/25/0010')
        self.assertNotContains(response, 'LCE/ND/BED/25/0009')
        self.assertEqual(response.context['session'], self.s2)

    def test_past_session_lists_students_with_results_there(self):
        self.seed_three_semesters()
        self.client.force_login(self.officer)
        response = self.client.get(self.codes_url, {'session': self.s1.id})
        self.assertContains(response, 'LCE/NCE/BED/24/0001')
        self.assertNotContains(response, 'LCE/NCE/SOS/25/0010')

    def test_level_and_department_filters(self):
        self.client.force_login(self.officer)
        by_level = self.client.get(self.codes_url, {'level': self.nce1.id})
        self.assertContains(by_level, 'LCE/NCE/SOS/25/0010')
        self.assertNotContains(by_level, 'LCE/NCE/BED/24/0001')
        by_dept = self.client.get(self.codes_url, {'department': self.dept.id})
        self.assertContains(by_dept, 'LCE/NCE/BED/24/0001')
        self.assertNotContains(by_dept, 'LCE/NCE/SOS/25/0010')

    def test_bulk_generate_is_filtered_and_idempotent(self):
        self.client.force_login(self.officer)
        response = self.client.post(self.bulk_url, {'session': self.s2.id, 'department': self.dept.id})
        self.assertEqual(response.status_code, 302)
        self.assertIn(f'department={self.dept.id}', response.url)
        self.assertEqual(set(ResultAccessCode.objects.values_list('student_id', flat=True)), {self.student.id})
        self.client.post(self.bulk_url, {'session': self.s2.id})
        self.assertEqual(set(ResultAccessCode.objects.values_list('student_id', flat=True)), {self.student.id, self.other_nce.id})
        before = dict(ResultAccessCode.objects.values_list('student_id', 'code'))
        self.client.post(self.bulk_url, {'session': self.s2.id})
        self.assertEqual(dict(ResultAccessCode.objects.values_list('student_id', 'code')), before)
        self.assertFalse(ResultAccessCode.objects.filter(student=self.nd_student).exists())
        self.assertTrue(all(c.generated_by == self.officer for c in ResultAccessCode.objects.all()))

    def test_single_generate_and_regenerate(self):
        url = reverse('accounts:exam_officer_generate_student_result_code', args=[self.student.id])
        self.client.force_login(self.officer)
        self.client.post(url, {'session': self.s2.id})
        old = ResultAccessCode.objects.get(student=self.student, academic_session=self.s2).code
        self.client.post(url, {'session': self.s2.id})
        new = ResultAccessCode.objects.get(student=self.student, academic_session=self.s2).code
        self.assertNotEqual(old, new)
        self.assertEqual(ResultAccessCode.objects.filter(student=self.student).count(), 1)
        self.client.force_login(self.student.user)
        self.post_code(old)
        self.assertFalse(ResultAccessCode.objects.get(code=new).is_used)
        self.post_code(new)
        self.assertTrue(ResultAccessCode.objects.get(code=new).is_used)

    def test_regenerating_used_code_replaces_it(self):
        self.seed_three_semesters()
        access = self.code_for(self.student, self.s1, used=True)
        old_code = access.code
        self.client.force_login(self.officer)
        response = self.client.post(reverse('accounts:exam_officer_generate_student_result_code', args=[self.student.id]),
                                    {'session': self.s1.id}, follow=True)
        access.refresh_from_db()
        self.assertNotEqual(access.code, old_code)
        self.assertIsNone(access.used_at)
        self.assertContains(response, 'The old code no longer works.')
        self.client.force_login(self.student.user)
        self.post_code(old_code)
        self.assertNotContains(self.client.get(RESULTS_URL), 'BED111')
        self.post_code(access.code)
        self.assertContains(self.client.get(RESULTS_URL), 'BED111')

    def test_officer_cannot_generate_for_other_programme(self):
        self.client.force_login(self.officer)
        url = reverse('accounts:exam_officer_generate_student_result_code', args=[self.nd_student.id])
        self.assertEqual(self.client.post(url, {'session': self.s2.id}).status_code, 404)
        self.assertFalse(ResultAccessCode.objects.filter(student=self.nd_student).exists())

    def test_generate_endpoints_reject_get(self):
        self.client.force_login(self.officer)
        self.assertEqual(self.client.get(self.bulk_url).status_code, 405)
        url = reverse('accounts:exam_officer_generate_student_result_code', args=[self.student.id])
        self.assertEqual(self.client.get(url).status_code, 405)

    def test_non_officers_blocked(self):
        for user in [self.student.user, User.objects.create_user(username='st', password='x', user_type='staff', is_verified=True)]:
            self.client.force_login(user)
            for url in [self.codes_url, self.print_url]:
                self.assertEqual(self.client.get(url).status_code, 302)
            self.client.post(self.bulk_url, {'session': self.s2.id})
        self.assertFalse(ResultAccessCode.objects.exists())

    def test_print_slips_include_used_codes(self):
        unused = self.code_for(self.student, self.s2)
        used = self.code_for(self.other_nce, self.s2, used=True)
        nd = self.code_for(self.nd_student, self.s2)
        self.client.force_login(self.officer)
        response = self.client.get(self.print_url, {'session': self.s2.id})
        self.assertContains(response, unused.code)
        self.assertContains(response, used.code)
        self.assertNotContains(response, nd.code)
        self.assertContains(response, 'Print 2 slips')

    def test_end_to_end_officer_generates_student_unlocks(self):
        self.seed_three_semesters()
        self.client.force_login(self.officer)
        self.client.post(self.bulk_url, {'session': self.s1.id})
        code = ResultAccessCode.objects.get(student=self.student, academic_session=self.s1).code
        self.client.force_login(self.student.user)
        self.post_code(code)
        self.assertContains(self.client.get(RESULTS_URL), 'BED111')
        self.client.force_login(self.officer)
        page = self.client.get(self.codes_url, {'session': self.s1.id})
        self.assertContains(page, 'Used ')

    @override_settings(DEBUG=False)
    def test_officer_pages_render_with_debug_off(self):
        self.code_for(self.student, self.s2)
        self.client.force_login(self.officer)
        self.assertEqual(self.client.get(self.codes_url).status_code, 200)
        self.assertEqual(self.client.get(self.print_url).status_code, 200)
        self.assertEqual(self.client.get(reverse('accounts:exam_officer_dashboard')).status_code, 200)

    # --- table print layout ---

    def test_table_print_groups_by_department(self):
        a = self.code_for(self.student, self.s2)        # Business Education
        b = self.code_for(self.other_nce, self.s2)      # Social Studies
        used = self.make_student('LCE/NCE/BED/25/0011', 'Used', 'Code', 'nce', self.nce1)
        u = self.code_for(used, self.s2, used=True)
        nd = self.code_for(self.nd_student, self.s2)
        late_id = self.make_student('LCE/NCE/ZZZ/25/0099', 'Late', 'Id', 'nce', self.nce1)  # Business Education, ID sorts last
        c = self.code_for(late_id, self.s2)
        self.client.force_login(self.officer)
        response = self.client.get(self.print_url, {'session': self.s2.id, 'layout': 'table'})
        self.assertTemplateUsed(response, 'accounts/exam_officer/print_result_codes_table.html')
        depts = response.context['departments']
        self.assertEqual([d.name for d, _ in depts], ['Business Education', 'Social Studies'])
        self.assertEqual([[c.code for c in rows] for _, rows in depts], [[a.code, u.code, c.code], [b.code]])
        self.assertNotContains(response, nd.code)
        self.assertContains(response, '<th>Signature</th>', html=False)
        self.assertEqual(response.content.decode().count('class="sheet"'), 2)
        self.assertContains(response, 'Print 2 departments (4 students)')

    def test_table_print_respects_department_filter_and_links_keep_filters(self):
        self.code_for(self.student, self.s2)
        theirs = self.code_for(self.other_nce, self.s2)
        self.client.force_login(self.officer)
        response = self.client.get(self.print_url, {'session': self.s2.id, 'department': self.dept.id, 'layout': 'table'})
        self.assertEqual(len(response.context['departments']), 1)
        self.assertNotContains(response, theirs.code)
        self.assertIn(f'department={self.dept.id}', response.context['slips_url'])
        self.assertNotIn('layout=table', response.context['slips_url'])
        slips = self.client.get(self.print_url, {'session': self.s2.id, 'department': self.dept.id})
        self.assertTemplateUsed(slips, 'accounts/exam_officer/print_result_codes.html')
        self.assertIn('layout=table', slips.context['table_url'])
        self.assertIn(f'department={self.dept.id}', slips.context['table_url'])

    def test_table_print_rows_sorted_by_id_and_query_count_fixed(self):
        from django.db import connection
        from django.test.utils import CaptureQueriesContext
        self.code_for(self.student, self.s2)
        self.client.force_login(self.officer)
        with CaptureQueriesContext(connection) as few:
            self.client.get(self.print_url, {'session': self.s2.id, 'layout': 'table'})
        for i in (30, 12, 21):
            s = self.make_student(f'LCE/NCE/BED/25/{i:04d}', 'Stu', str(i), 'nce', self.nce1)
            self.code_for(s, self.s2)
        with CaptureQueriesContext(connection) as many:
            response = self.client.get(self.print_url, {'session': self.s2.id, 'layout': 'table'})
        self.assertEqual(len(few), len(many))
        ids = [c.student.user.id_number for c in response.context['departments'][0][1]]
        self.assertEqual(ids, sorted(ids))

    def test_table_print_empty_and_blocked_for_non_officers(self):
        self.client.force_login(self.officer)
        response = self.client.get(self.print_url, {'session': self.s2.id, 'layout': 'table'})
        self.assertContains(response, 'No codes to print')
        self.client.force_login(self.student.user)
        self.assertEqual(self.client.get(self.print_url, {'layout': 'table'}).status_code, 302)

    def test_result_codes_page_has_table_button(self):
        self.code_for(self.student, self.s2)
        self.client.force_login(self.officer)
        self.assertContains(self.client.get(self.codes_url), 'Print as table (per department)')


class ResultsSheetTests(TestCase):
    make_student = classmethod(StudentResultsTests.make_student.__func__)
    add_result = StudentResultsTests.add_result
    seed_three_semesters = StudentResultsTests.seed_three_semesters
    url = reverse('accounts:exam_officer_results_sheet')

    @classmethod
    def setUpTestData(cls):
        StudentResultsTests.setUpTestData.__func__(cls)  # student is NCE 2 in 2025/2026, was NCE 1 in 2024/2025
        officer = User.objects.create_user(username='examnce', password='x', user_type='exam_officer', is_verified=True)
        ExamOfficerProfile.objects.update_or_create(user=officer, defaults=dict(staff_id='EXO-1', can_manage_nce=True))
        cls.officer = officer
        cls.nd_faculty = Faculty.objects.create(name='School of ND', short_name='ND', programme_type='nd')
        cls.nd_dept = Department.objects.create(faculty=cls.nd_faculty, name='Computer Science ND', short_name='CSN')

    def setUp(self):
        self.client.force_login(self.officer)

    def sheet(self, session, level, department=None, semester='both'):
        return self.client.get(self.url, {'session': session.id, 'department': (department or self.dept).id,
                                          'level': level.id, 'semester': semester})

    def row_for(self, response, student):
        return next(r for r in response.context['student_results'] if r['student'] == student)

    def test_past_session_shows_promoted_students(self):
        self.seed_three_semesters()
        response = self.sheet(self.s1, self.nce1)
        self.assertEqual(response.context['total_students'], 1)
        row = self.row_for(response, self.student)
        self.assertEqual(row['passed'], 'BED111(A), BED121(A), EDU111(E), EDU121(B), GSE111(B), GSE121(D)')
        self.assertEqual(row['failed'], 'NIL')

    def test_past_session_other_level_is_empty(self):
        self.seed_three_semesters()
        self.assertEqual(self.sheet(self.s1, self.nce2).context['total_students'], 0)

    def test_current_session_lists_current_students_with_and_without_results(self):
        self.seed_three_semesters()
        no_results = self.make_student('LCE/NCE/BED/25/0050', 'New', 'Student', 'nce', self.nce2)
        response = self.sheet(self.s2, self.nce2)
        self.assertEqual(response.context['total_students'], 2)
        row = self.row_for(response, self.student)
        self.assertEqual((row['passed'], row['failed']), ('BED211(A)', 'BED212(F)'))
        self.assertEqual(self.row_for(response, no_results)['passed'], '—')

    def test_semester_filter_on_past_session(self):
        self.seed_three_semesters()
        row = self.row_for(self.sheet(self.s1, self.nce1, semester='second'), self.student)
        self.assertEqual(row['passed'], 'BED121(A), EDU121(B), GSE121(D)')

    def test_other_programme_department_not_shown(self):
        nd_student = self.make_student('LCE/ND/CSN/24/0001', 'Nd', 'Student', 'nd', self.nd1)
        StudentProfile.objects.filter(pk=nd_student.pk).update(department=self.nd_dept)
        self.add_result(nd_student, 'COM101', 2, 30, 50, self.s2, 'first', self.nd1)
        response = self.sheet(self.s2, self.nd1, department=self.nd_dept)
        self.assertIsNone(response.context['selected_department'])
        self.assertEqual(response.context['total_students'], 0)

    def test_query_count_does_not_grow_with_students(self):
        from django.db import connection
        from django.test.utils import CaptureQueriesContext
        self.seed_three_semesters()
        with CaptureQueriesContext(connection) as few:
            self.sheet(self.s1, self.nce1)
        for i in range(15):
            s = self.make_student(f'LCE/NCE/BED/24/{i+100:04d}', 'Extra', str(i), 'nce', self.nce2)
            self.add_result(s, 'BED111', 2, 20, 50, self.s1, 'first', self.nce1)
        with CaptureQueriesContext(connection) as many:
            response = self.sheet(self.s1, self.nce1)
        self.assertEqual(response.context['total_students'], 16)
        self.assertEqual(len(few), len(many))

    @override_settings(DEBUG=False)
    def test_renders_with_debug_off(self):
        self.seed_three_semesters()
        response = self.sheet(self.s1, self.nce1)
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'BED111(A)')


class ExamOfficerCreateStudentTests(TestCase):
    url = reverse('accounts:exam_officer_create_student')
    make_student = classmethod(StudentResultsTests.make_student.__func__)

    @classmethod
    def setUpTestData(cls):
        StudentResultsTests.setUpTestData.__func__(cls)
        cls.nd_faculty = Faculty.objects.create(name='School of ND', short_name='ND', programme_type='nd')
        cls.nd_dept = Department.objects.create(faculty=cls.nd_faculty, name='Computer Science ND', short_name='CSN')
        cls.officer = User.objects.create_user(username='examnce', password='x', user_type='exam_officer', is_verified=True)
        ExamOfficerProfile.objects.update_or_create(user=cls.officer, defaults=dict(staff_id='EXO-1', can_manage_nce=True))
        cls.both = User.objects.create_user(username='examboth', password='x', user_type='exam_officer', is_verified=True)
        ExamOfficerProfile.objects.update_or_create(user=cls.both, defaults=dict(staff_id='EXO-2', can_manage_nce=True, can_manage_nd=True))

    def setUp(self):
        self.client.force_login(self.officer)

    def data(self, **overrides):
        d = dict(first_name='Zainab', last_name='Ibrahim', email='', id_number='LCE/NCE/BED/26/0001', gender='F',
                 department=self.dept.id, level=self.nce1.id, admission_year='2026', session=self.s2.id)
        d.update(overrides)
        return d

    def assert_not_created(self, response, message, id_number='LCE/NCE/BED/26/0001'):
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, message)
        self.assertFalse(User.objects.filter(id_number=id_number).exists())

    def test_creates_student_with_id_as_password(self):
        response = self.client.post(self.url, self.data(email='zainab@example.com'), follow=True)
        self.assertRedirects(response, self.url)
        self.assertContains(response, 'Created Zainab Ibrahim (LCE/NCE/BED/26/0001). Their password is their ID number.')
        user = User.objects.get(id_number='LCE/NCE/BED/26/0001')
        self.assertEqual((user.user_type, user.is_verified, user.email), ('student', True, 'zainab@example.com'))
        self.assertTrue(user.check_password('LCE/NCE/BED/26/0001'))
        p = user.studentprofile
        self.assertEqual((p.department, p.faculty, p.programme_type, p.current_level, p.current_session, p.gender, p.admission_year),
                         (self.dept, self.faculty, 'nce', self.nce1, self.s2, 'F', '2026'))

    def test_new_student_can_log_in_and_appears_in_result_codes(self):
        from urllib.parse import urlencode
        self.client.post(self.url, self.data())
        codes_page = self.client.get(reverse('accounts:exam_officer_result_codes'))
        self.assertContains(codes_page, 'LCE/NCE/BED/26/0001')
        student_client = self.client_class()
        response = student_client.post(reverse('student_login'),
                                       urlencode({'username': 'LCE/NCE/BED/26/0001', 'password': 'LCE/NCE/BED/26/0001'}),
                                       content_type='application/x-www-form-urlencoded')
        self.assertRedirects(response, reverse('dashboard:student_dashboard'), fetch_redirect_response=False)

    def test_required_fields(self):
        response = self.client.post(self.url, self.data(first_name='', id_number='', gender=''))
        for msg in ['First name is required.', 'ID number is required.', 'Gender is required.']:
            self.assertContains(response, msg)
        self.assertEqual(User.objects.filter(user_type='student', first_name='').count(), 0)

    def test_duplicate_id_and_email_rejected(self):
        response = self.client.post(self.url, self.data(id_number='lce/nce/bed/24/0001'))
        self.assertContains(response, 'already exists')
        self.assertEqual(User.objects.filter(id_number__iexact='LCE/NCE/BED/24/0001').count(), 1)
        User.objects.create_user(username='taken', password='x', email='taken@example.com', user_type='staff')
        self.assert_not_created(self.client.post(self.url, self.data(email='TAKEN@example.com')), 'already exists')

    def test_department_outside_programmes_rejected(self):
        self.assert_not_created(self.client.post(self.url, self.data(department=self.nd_dept.id, level=self.nd1.id)),
                                'Choose a department in your programmes.')

    def test_level_must_match_department_programme(self):
        self.client.force_login(self.both)
        self.assert_not_created(self.client.post(self.url, self.data(level=self.nd1.id)), 'ND 1 is not a NCE level.')

    def test_form_keeps_values_after_error(self):
        response = self.client.post(self.url, self.data(gender=''))
        self.assertContains(response, 'value="Zainab"')
        self.assertContains(response, 'value="LCE/NCE/BED/26/0001"')

    def test_failure_rolls_back_and_shows_error(self):
        from unittest import mock
        with mock.patch('accounts.exam_officer_views.StudentProfile.objects.update_or_create', side_effect=RuntimeError('boom')):
            response = self.client.post(self.url, self.data())
        self.assert_not_created(response, 'Could not create the student. Nothing was saved')

    def test_page_only_lists_officer_programmes(self):
        response = self.client.get(self.url)
        self.assertContains(response, 'Business Education')
        self.assertNotContains(response, 'Computer Science ND')
        self.assertNotContains(response, '>ND 1<')

    def test_non_officers_blocked(self):
        staff = User.objects.create_user(username='st', password='x', user_type='staff', is_verified=True)
        for user in [self.student.user, staff]:
            self.client.force_login(user)
            self.assertEqual(self.client.get(self.url).status_code, 302)
            self.client.post(self.url, self.data())
        self.assertFalse(User.objects.filter(id_number='LCE/NCE/BED/26/0001').exists())

    @override_settings(HOD_CREATE_STUDENT_ENABLED=True)
    def test_sidebar_link_and_hod_page_still_work(self):
        self.assertContains(self.client.get(reverse('accounts:exam_officer_dashboard')), self.url)
        hod = User.objects.create_user(username='hod', password='x', user_type='staff', is_verified=True)
        StaffProfile.objects.filter(user=hod).update(is_head_of_department=True)
        self.client.force_login(hod)
        self.assertEqual(self.client.get(reverse('accounts:create_student')).status_code, 200)

    @override_settings(DEBUG=False)
    def test_renders_with_debug_off(self):
        self.assertEqual(self.client.get(self.url).status_code, 200)


class ExamOfficerStudentListEditTests(TestCase):
    make_student = classmethod(StudentResultsTests.make_student.__func__)
    add_result = StudentResultsTests.add_result
    list_url = reverse('accounts:exam_officer_students')

    @classmethod
    def setUpTestData(cls):
        StudentResultsTests.setUpTestData.__func__(cls)
        cls.dept2 = Department.objects.create(faculty=cls.faculty, name='Social Studies', short_name='SOS')
        cls.nd_faculty = Faculty.objects.create(name='School of ND', short_name='ND', programme_type='nd')
        cls.nd_dept = Department.objects.create(faculty=cls.nd_faculty, name='Computer Science ND', short_name='CSN')
        cls.officer = User.objects.create_user(username='examnce', password='x', user_type='exam_officer', is_verified=True)
        ExamOfficerProfile.objects.update_or_create(user=cls.officer, defaults=dict(staff_id='EXO-1', can_manage_nce=True))
        cls.newer = cls.make_student('LCE/NCE/SOS/26/0007', 'Typo', 'Nmae', 'nce', cls.nce1)
        User.objects.filter(pk=cls.newer.user.pk).update(date_joined=timezone.now() + datetime.timedelta(minutes=5))
        StudentProfile.objects.filter(pk=cls.newer.pk).update(department=cls.dept2)
        User.objects.filter(pk=cls.newer.user.pk).update(password=make_password_for('LCE/NCE/SOS/26/0007'))
        cls.nd_student = cls.make_student('LCE/ND/CSN/26/0001', 'Nd', 'Student', 'nd', cls.nd1)
        StudentProfile.objects.filter(pk=cls.nd_student.pk).update(department=cls.nd_dept)

    def setUp(self):
        self.client.force_login(self.officer)

    def edit_url(self, student):
        return reverse('accounts:exam_officer_edit_student', args=[student.id])

    def form(self, student, **overrides):
        u = User.objects.get(pk=student.user_id); p = StudentProfile.objects.get(pk=student.pk)
        d = dict(first_name=u.first_name, last_name=u.last_name, email=u.email or '', id_number=u.id_number,
                 gender=p.gender or 'F', department=p.department_id, level=p.current_level_id,
                 admission_year=p.admission_year, session=p.current_session_id or '')
        d.update(overrides)
        return d

    # --- list ---

    def test_list_shows_programme_students_newest_first(self):
        response = self.client.get(self.list_url)
        ids = [s.user.id_number for s in response.context['page_obj']]
        self.assertEqual(ids, ['LCE/NCE/SOS/26/0007', 'LCE/NCE/BED/24/0001'])
        self.assertNotContains(response, 'LCE/ND/CSN/26/0001')
        self.assertContains(response, self.edit_url(self.newer))

    def test_list_filters(self):
        get = lambda **f: [s.user.id_number for s in self.client.get(self.list_url, f).context['page_obj']]
        self.assertEqual(get(department=self.dept.id), ['LCE/NCE/BED/24/0001'])
        self.assertEqual(get(level=self.nce1.id), ['LCE/NCE/SOS/26/0007'])
        self.assertEqual(get(session=self.s1.id), [])
        self.assertEqual(get(q='typo'), ['LCE/NCE/SOS/26/0007'])
        self.assertEqual(get(q='BED/24'), ['LCE/NCE/BED/24/0001'])

    def test_list_query_count_fixed(self):
        from django.db import connection
        from django.test.utils import CaptureQueriesContext
        with CaptureQueriesContext(connection) as few:
            self.client.get(self.list_url)
        for i in range(20):
            self.make_student(f'LCE/NCE/BED/26/{i+100:04d}', 'Bulk', str(i), 'nce', self.nce1)
        with CaptureQueriesContext(connection) as many:
            response = self.client.get(self.list_url)
        self.assertEqual(response.context['page_obj'].paginator.count, 22)
        self.assertEqual(len(few), len(many))

    # --- edit ---

    def test_edit_form_prefilled(self):
        response = self.client.get(self.edit_url(self.newer))
        self.assertContains(response, 'Edit Student')
        self.assertContains(response, 'value="Typo"')
        self.assertContains(response, 'value="LCE/NCE/SOS/26/0007"')
        self.assertContains(response, 'Save Changes')

    def test_edit_fixes_details(self):
        next_url = self.list_url + '?q=typo'
        response = self.client.post(self.edit_url(self.newer), self.form(
            self.newer, first_name='Tobi', last_name='Name', email='tobi@example.com', gender='M',
            department=self.dept.id, level=self.nce2.id, session=self.s1.id, next=next_url))
        self.assertRedirects(response, next_url, fetch_redirect_response=False)
        p = StudentProfile.objects.select_related('user').get(pk=self.newer.pk)
        self.assertEqual((p.user.first_name, p.user.last_name, p.user.email, p.gender), ('Tobi', 'Name', 'tobi@example.com', 'M'))
        self.assertEqual((p.department, p.faculty, p.programme_type, p.current_level, p.current_session),
                         (self.dept, self.faculty, 'nce', self.nce2, self.s1))

    def test_fixing_id_moves_password_when_still_old_id(self):
        followed = self.client.post(self.edit_url(self.newer), self.form(self.newer, id_number='LCE/NCE/SOS/26/0008'), follow=True)
        self.assertContains(followed, 'Their password is now their new ID number.')
        u = User.objects.get(pk=self.newer.user_id)
        self.assertEqual(u.id_number, 'LCE/NCE/SOS/26/0008')
        self.assertTrue(u.check_password('LCE/NCE/SOS/26/0008'))
        self.assertFalse(u.check_password('LCE/NCE/SOS/26/0007'))

    def test_fixing_id_keeps_password_student_chose(self):
        u = User.objects.get(pk=self.newer.user_id); u.set_password('MyOwnPass99!'); u.save()
        self.client.post(self.edit_url(self.newer), self.form(self.newer, id_number='LCE/NCE/SOS/26/0008'))
        u.refresh_from_db()
        self.assertEqual(u.id_number, 'LCE/NCE/SOS/26/0008')
        self.assertTrue(u.check_password('MyOwnPass99!'))

    def test_saving_without_changing_id_keeps_password(self):
        self.client.post(self.edit_url(self.newer), self.form(self.newer, first_name='Tobi'))
        self.assertTrue(User.objects.get(pk=self.newer.user_id).check_password('LCE/NCE/SOS/26/0007'))

    def test_duplicate_id_and_email_rejected_but_own_allowed(self):
        User.objects.filter(pk=self.newer.user_id).update(email='mine@example.com')
        response = self.client.post(self.edit_url(self.newer), self.form(self.newer, id_number='lce/nce/bed/24/0001'))
        self.assertContains(response, 'already exists')
        User.objects.create_user(username='t', password='x', email='taken@example.com', user_type='staff')
        response = self.client.post(self.edit_url(self.newer), self.form(self.newer, email='TAKEN@example.com'))
        self.assertContains(response, 'already exists')
        self.assertEqual(User.objects.get(pk=self.newer.user_id).id_number, 'LCE/NCE/SOS/26/0007')
        ok = self.client.post(self.edit_url(self.newer), self.form(self.newer, first_name='Same'))
        self.assertEqual(ok.status_code, 302)

    def test_invalid_department_or_level_changes_nothing(self):
        before = StudentProfile.objects.get(pk=self.newer.pk).department_id
        r1 = self.client.post(self.edit_url(self.newer), self.form(self.newer, department=self.nd_dept.id, level=self.nd1.id))
        self.assertContains(r1, 'Choose a department in your programmes.')
        r2 = self.client.post(self.edit_url(self.newer), self.form(self.newer, first_name='', level=self.nce2.id))
        self.assertContains(r2, 'First name is required.')
        p = StudentProfile.objects.get(pk=self.newer.pk)
        self.assertEqual((p.department_id, p.current_level), (before, self.nce1))

    def test_other_programme_student_not_editable(self):
        self.assertEqual(self.client.get(self.edit_url(self.nd_student)).status_code, 404)
        self.assertEqual(self.client.post(self.edit_url(self.nd_student), {'first_name': 'X'}).status_code, 404)

    def test_next_cannot_point_offsite(self):
        response = self.client.post(self.edit_url(self.newer), self.form(self.newer, next='https://evil.example.com/'))
        self.assertRedirects(response, self.list_url, fetch_redirect_response=False)

    def test_results_untouched_by_edit(self):
        r = self.add_result(self.student, 'BED111', 2, 20, 50, self.s1, 'first', self.nce1)
        self.client.post(self.edit_url(self.student), self.form(self.student, level=self.nce1.id, first_name='Renamed'))
        r.refresh_from_db()
        self.assertEqual((r.student_id, r.level, r.total_score), (self.student.id, self.nce1, Decimal('70.0')))

    def test_non_officers_blocked(self):
        for user in [self.student.user, User.objects.create_user(username='st', password='x', user_type='staff', is_verified=True)]:
            self.client.force_login(user)
            self.assertEqual(self.client.get(self.list_url).status_code, 302)
            self.client.post(self.edit_url(self.newer), self.form(self.newer, first_name='Hacked'))
        self.assertEqual(User.objects.get(pk=self.newer.user_id).first_name, 'Typo')

    @override_settings(DEBUG=False)
    def test_pages_render_with_debug_off(self):
        self.assertEqual(self.client.get(self.list_url).status_code, 200)
        self.assertEqual(self.client.get(self.edit_url(self.newer)).status_code, 200)
        self.assertContains(self.client.get(reverse('accounts:exam_officer_dashboard')), self.list_url)


def make_password_for(raw):
    from django.contrib.auth.hashers import make_password
    return make_password(raw)


class PastSessionResultUploadTests(TestCase):
    """ND 1 students in 2024/2025 who were promoted to ND 2 for 2025/2026 still need their ND 1 results entered."""
    make_student = classmethod(StudentResultsTests.make_student.__func__)

    @classmethod
    def setUpTestData(cls):
        StudentResultsTests.setUpTestData.__func__(cls)  # s1=2024/2025, s2=2025/2026 (active), nce1/nce2/nd1
        cls.nd_faculty = Faculty.objects.create(name='School of ND', short_name='ND', programme_type='nd')
        cls.nd_dept = Department.objects.create(faculty=cls.nd_faculty, name='Computer Science ND', short_name='CSN')
        cls.nd2, _ = Level.objects.get_or_create(name='ND2', defaults={'display_name': 'ND 2', 'order': 6, 'programme_type': 'nd'})
        cls.officer = User.objects.create_user(username='examnd', password='x', user_type='exam_officer', is_verified=True)
        ExamOfficerProfile.objects.update_or_create(user=cls.officer, defaults=dict(staff_id='EXO-ND', can_manage_nd=True))
        cls.nd1_course = Course.objects.create(code='CSN111', title='Intro to Computing', credits=3, semester='first', academic_session=cls.s1)
        cls.nd2_course = Course.objects.create(code='CSN211', title='Databases', credits=3, semester='first', academic_session=cls.s2)
        CourseOffering.objects.create(course=cls.nd1_course, department=cls.nd_dept, level=cls.nd1)
        CourseOffering.objects.create(course=cls.nd2_course, department=cls.nd_dept, level=cls.nd2)
        cls.promoted = cls.nd_student('LCE/ND/CSN/24/0001', 'Promoted', 'Student', cls.nd2, cls.s2)   # was ND1 in 2024/2025
        cls.new_intake = cls.nd_student('LCE/ND/CSN/25/0002', 'New', 'Intake', cls.nd1, cls.s2)       # joined in 2025/2026
        cls.older = cls.nd_student('LCE/ND/CSN/23/0003', 'Older', 'Cohort', cls.nd2, cls.s1)          # was already ND2 in 2024/2025

    @classmethod
    def nd_student(cls, id_number, first, last, level, session):
        s = cls.make_student(id_number, first, last, 'nd', level)
        StudentProfile.objects.filter(pk=s.pk).update(department=cls.nd_dept, faculty=cls.nd_faculty, current_session=session)
        return StudentProfile.objects.get(pk=s.pk)

    def setUp(self):
        self.client.force_login(self.officer)

    def upload_url(self, course):
        return reverse('accounts:exam_officer_upload_results', args=[course.id])

    def listed(self, course, session):
        response = self.client.get(self.upload_url(course), {'session': session.id})
        self.assertEqual(response.status_code, 200)
        return {row['student'].user.id_number for row in response.context['students_data']}

    def post_scores(self, course, session, scores):
        data = {}
        for student, (test, exam) in scores.items():
            data[f'test_{student.id}'] = test
            data[f'exam_{student.id}'] = exam
        return self.client.post(self.upload_url(course) + f'?session={session.id}', data)

    def test_promoted_student_listed_for_previous_session_at_old_level(self):
        listed = self.listed(self.nd1_course, self.s1)
        self.assertIn('LCE/ND/CSN/24/0001', listed)
        self.assertNotIn('LCE/ND/CSN/25/0002', listed)   # not here yet in 2024/2025
        self.assertNotIn('LCE/ND/CSN/23/0003', listed)   # was ND 2 then, not ND 1

    def test_older_cohort_listed_for_their_own_level_in_that_session(self):
        self.assertEqual(self.listed(self.nd2_course, self.s1), {'LCE/ND/CSN/23/0003'})

    def test_current_session_listing_unchanged(self):
        self.assertEqual(self.listed(self.nd2_course, self.s2), {'LCE/ND/CSN/24/0001'})
        self.assertEqual(self.listed(self.nd1_course, self.s2), {'LCE/ND/CSN/25/0002'})

    def test_saving_past_results_keeps_the_level_they_were_at(self):
        response = self.post_scores(self.nd1_course, self.s1, {self.promoted: ('30', '50')})
        self.assertEqual(response.status_code, 302)
        result = Result.objects.get(student=self.promoted, course=self.nd1_course)
        self.assertEqual((result.academic_session, result.level, result.total_score, result.grade), (self.s1, self.nd1, Decimal('80.0'), 'A'))
        gpa = SemesterGPA.objects.get(student=self.promoted, academic_session=self.s1, semester='first')
        self.assertEqual((gpa.level, float(gpa.gpa), gpa.total_credits), (self.nd1, 4.0, 3))
        self.promoted.refresh_from_db()
        self.assertEqual((self.promoted.current_level, self.promoted.current_session), (self.nd2, self.s2))

    def test_adding_old_results_refreshes_cgpa_on_later_semesters(self):
        self.post_scores(self.nd2_course, self.s2, {self.promoted: ('20', '40')})       # 60 -> BC 3.0
        later = SemesterGPA.objects.get(student=self.promoted, academic_session=self.s2)
        self.assertEqual(float(later.cgpa), 3.0)
        self.post_scores(self.nd1_course, self.s1, {self.promoted: ('30', '50')})       # 80 -> A 4.0, added afterwards
        later.refresh_from_db()
        self.assertEqual(float(later.gpa), 3.0)
        self.assertEqual(float(later.cgpa), 3.5)                                         # (4*3 + 3*3) / 6
        self.assertEqual(SemesterGPA.objects.get(student=self.promoted, academic_session=self.s1).level, self.nd1)

    def test_scores_limits_still_enforced_for_past_session(self):
        self.post_scores(self.nd1_course, self.s1, {self.promoted: ('45', '50')})       # ND test max is 40
        self.assertFalse(Result.objects.filter(student=self.promoted).exists())

    def test_past_results_show_under_old_level_on_results_sheet_and_student_page(self):
        self.post_scores(self.nd1_course, self.s1, {self.promoted: ('30', '50')})
        sheet = self.client.get(reverse('accounts:exam_officer_results_sheet'),
                                {'session': self.s1.id, 'department': self.nd_dept.id, 'level': self.nd1.id})
        self.assertEqual([r['student'] for r in sheet.context['student_results']], [self.promoted])
        self.assertIn('CSN111(A)', sheet.context['student_results'][0]['passed'])
        ResultAccessCode.objects.create(student=self.promoted, academic_session=self.s1)
        code = ResultAccessCode.objects.get(student=self.promoted).code
        self.client.force_login(self.promoted.user)
        self.client.post(reverse('accounts:unlock_student_results'), {'code': code})
        page = self.client.get(RESULTS_URL)
        self.assertContains(page, 'CSN111')
        self.assertEqual(page.context['semesters'][0]['level'], self.nd1)

    def test_course_picker_counts_past_cohort(self):
        response = self.client.get(reverse('accounts:exam_officer_select_course'),
                                   {'session': self.s1.id, 'q': 'CSN111'})
        row = response.context['course_data'][0]
        self.assertEqual((row['total_eligible'], row['results_done'], row['is_complete']), (1, 0, False))
        self.post_scores(self.nd1_course, self.s1, {self.promoted: ('30', '50')})
        row = self.client.get(reverse('accounts:exam_officer_select_course'),
                              {'session': self.s1.id, 'q': 'CSN111'}).context['course_data'][0]
        self.assertEqual((row['total_eligible'], row['results_done'], row['is_complete']), (1, 1, True))

    def test_other_programme_course_not_uploadable(self):
        nce_officer = User.objects.create_user(username='examnce', password='x', user_type='exam_officer', is_verified=True)
        ExamOfficerProfile.objects.update_or_create(user=nce_officer, defaults=dict(staff_id='EXO-NCE', can_manage_nce=True))
        self.client.force_login(nce_officer)
        response = self.client.get(self.upload_url(self.nd1_course), {'session': self.s1.id})
        self.assertRedirects(response, reverse('accounts:exam_officer_select_course'), fetch_redirect_response=False)

    def test_query_count_does_not_grow_with_cohort(self):
        from django.db import connection
        from django.test.utils import CaptureQueriesContext
        with CaptureQueriesContext(connection) as few:
            self.client.get(self.upload_url(self.nd1_course), {'session': self.s1.id})
        for i in range(15):
            self.nd_student(f'LCE/ND/CSN/24/{i+100:04d}', 'Bulk', str(i), self.nd2, self.s2)
        with CaptureQueriesContext(connection) as many:
            response = self.client.get(self.upload_url(self.nd1_course), {'session': self.s1.id})
        self.assertEqual(len(response.context['students_data']), 16)
        self.assertEqual(len(few), len(many))

    @override_settings(STAFF_RESULT_UPLOAD_ENABLED=True)
    def test_assigned_staff_get_the_same_past_session_list(self):
        staff_user = User.objects.create_user(username='lecturer', password='x', user_type='staff', is_verified=True)
        staff = StaffProfile.objects.get(user=staff_user)
        CourseStaffAssignment.objects.create(staff=staff, course=self.nd1_course, assigned_by=self.officer)
        self.client.force_login(staff_user)
        url = reverse('accounts:staff_upload_result', args=[self.nd1_course.id])
        response = self.client.get(url, {'session': self.s1.id})
        self.assertEqual({r['student'].user.id_number for r in response.context['students_data']}, {'LCE/ND/CSN/24/0001'})
        data = {f'test_{self.promoted.id}': '30', f'exam_{self.promoted.id}': '50'}
        self.client.post(url + f'?session={self.s1.id}', data)
        result = Result.objects.get(student=self.promoted, course=self.nd1_course)
        self.assertEqual((result.academic_session, result.level), (self.s1, self.nd1))

    def test_upload_page_shows_the_level_being_recorded_not_current_level(self):
        response = self.client.get(self.upload_url(self.nd1_course), {'session': self.s1.id})
        row = response.context['students_data'][0]
        self.assertEqual((row['student'], row['level']), (self.promoted, self.nd1))
        self.assertContains(response, '>ND 1</span>')
        self.post_scores(self.nd1_course, self.s1, {self.promoted: ('30', '50')})
        again = self.client.get(self.upload_url(self.nd1_course), {'session': self.s1.id})
        self.assertEqual(again.context['students_data'][0]['level'], self.nd1)
        current = self.client.get(self.upload_url(self.nd2_course), {'session': self.s2.id})
        self.assertEqual(current.context['students_data'][0]['level'], self.nd2)


class CarryoverResultTests(TestCase):
    """A student who failed a course sits it again with the students now taking it for the first time."""
    make_student = classmethod(StudentResultsTests.make_student.__func__)
    nd_student = classmethod(PastSessionResultUploadTests.nd_student.__func__)
    upload_url = PastSessionResultUploadTests.upload_url
    listed = PastSessionResultUploadTests.listed
    post_scores = PastSessionResultUploadTests.post_scores

    @classmethod
    def setUpTestData(cls):
        PastSessionResultUploadTests.setUpTestData.__func__(cls)
        # promoted: ND1 in 2024/2025 (failed CSN111), ND2 in 2025/2026.  new_intake: ND1 junior in 2025/2026.
        cls.s0 = make_session('2023/2024', 2023)
        cls.s3 = make_session('2026/2027', 2026)
        cls.fail(cls.promoted, cls.nd1_course, cls.s1, cls.nd1, 10, 20)

    @classmethod
    def fail(cls, student, course, session, level, test, exam):
        return Result.objects.create(student=student, course=course, academic_session=session, semester=course.semester,
                                     level=level, test_score=Decimal(test), exam_score=Decimal(exam))

    def setUp(self):
        self.client.force_login(self.officer)

    def rows(self, course, session):
        response = self.client.get(self.upload_url(course), {'session': session.id})
        return {r['student'].user.id_number: r for r in response.context['students_data']}

    def test_failed_student_listed_with_juniors(self):
        rows = self.rows(self.nd1_course, self.s2)
        self.assertEqual(set(rows), {'LCE/ND/CSN/24/0001', 'LCE/ND/CSN/25/0002'})
        carry, junior = rows['LCE/ND/CSN/24/0001'], rows['LCE/ND/CSN/25/0002']
        self.assertEqual((carry['is_carryover'], carry['failed_in'], carry['level']), (True, '2024/2025', self.nd2))
        self.assertEqual((junior['is_carryover'], junior['level']), (False, self.nd1))
        self.assertContains(self.client.get(self.upload_url(self.nd1_course), {'session': self.s2.id}),
                            'Carry-over &bull; failed 2024/2025')

    def test_students_who_passed_are_not_listed(self):
        self.fail(self.older, self.nd1_course, self.s0, self.nd1, 30, 40)   # passed in 2023/2024
        self.assertNotIn('LCE/ND/CSN/23/0003', self.rows(self.nd1_course, self.s2))

    def test_failure_in_another_course_does_not_list(self):
        self.fail(self.older, self.nd2_course, self.s0, self.nd2, 5, 10)
        self.assertNotIn('LCE/ND/CSN/23/0003', self.rows(self.nd1_course, self.s2))

    def test_failed_then_passed_is_no_longer_a_carryover(self):
        self.fail(self.older, self.nd1_course, self.s0, self.nd1, 5, 10)    # failed 2023/2024
        self.fail(self.older, self.nd1_course, self.s1, self.nd1, 30, 40)   # passed 2024/2025
        self.assertNotIn('LCE/ND/CSN/23/0003', self.rows(self.nd1_course, self.s2))

    def test_failed_twice_is_still_a_carryover_and_shows_both_sessions(self):
        self.fail(self.promoted, self.nd1_course, self.s0, self.nd1, 5, 10)
        row = self.rows(self.nd1_course, self.s2)['LCE/ND/CSN/24/0001']
        self.assertEqual(row['failed_in'], '2023/2024, 2024/2025')

    def test_failure_session_itself_is_not_a_carryover(self):
        row = self.rows(self.nd1_course, self.s1)['LCE/ND/CSN/24/0001']      # the failed result is listed, not flagged
        self.assertFalse(row['is_carryover'])
        self.assertEqual(row['grade'], 'F')

    def test_resit_saved_in_new_session_at_current_level_and_old_failure_kept(self):
        self.post_scores(self.nd1_course, self.s2, {
            self.promoted: ('30', '30'),            # carry-over -> 60, BC
            self.new_intake: ('20', '40'),          # junior -> 60
        })
        resit = Result.objects.get(student=self.promoted, course=self.nd1_course, academic_session=self.s2)
        self.assertEqual((resit.level, resit.grade, resit.total_score), (self.nd2, 'BC', Decimal('60.0')))
        old = Result.objects.get(student=self.promoted, course=self.nd1_course, academic_session=self.s1)
        self.assertEqual((old.grade, old.level), ('F', self.nd1))
        junior = Result.objects.get(student=self.new_intake, course=self.nd1_course, academic_session=self.s2)
        self.assertEqual(junior.level, self.nd1)
        gpa = SemesterGPA.objects.get(student=self.promoted, academic_session=self.s2, semester='first')
        self.assertEqual((gpa.level, float(gpa.gpa)), (self.nd2, 3.0))

    def test_editing_a_saved_resit_keeps_its_level(self):
        self.post_scores(self.nd1_course, self.s2, {self.promoted: ('30', '30')})
        self.post_scores(self.nd1_course, self.s2, {self.promoted: ('35', '40')})
        resit = Result.objects.get(student=self.promoted, course=self.nd1_course, academic_session=self.s2)
        self.assertEqual((resit.level, resit.total_score), (self.nd2, Decimal('75.0')))
        self.assertEqual(Result.objects.filter(student=self.promoted, course=self.nd1_course).count(), 2)

    def test_passing_the_resit_removes_carryover_in_later_sessions(self):
        self.post_scores(self.nd1_course, self.s2, {self.promoted: ('30', '30')})
        self.assertNotIn('LCE/ND/CSN/24/0001', self.rows(self.nd1_course, self.s3))
        self.assertTrue(self.rows(self.nd1_course, self.s2)['LCE/ND/CSN/24/0001']['is_carryover'])   # still shown where it was sat

    def test_failing_the_resit_keeps_them_for_next_session(self):
        self.post_scores(self.nd1_course, self.s2, {self.promoted: ('5', '10')})
        self.assertIn('LCE/ND/CSN/24/0001', self.rows(self.nd1_course, self.s3))

    def test_student_sees_both_attempts_in_their_sessions(self):
        self.post_scores(self.nd1_course, self.s2, {self.promoted: ('30', '30')})
        for session in (self.s1, self.s2):
            ResultAccessCode.objects.create(student=self.promoted, academic_session=session)
        self.client.force_login(self.promoted.user)
        for session in (self.s1, self.s2):
            code = ResultAccessCode.objects.get(student=self.promoted, academic_session=session).code
            self.client.post(reverse('accounts:unlock_student_results'), {'code': code})
        page = self.client.get(RESULTS_URL)
        sems = {s['session'].name: s for s in page.context['semesters']}
        self.assertEqual([(r.course.code, r.grade) for r in sems['2024/2025']['results']], [('CSN111', 'F')])
        self.assertEqual([(r.course.code, r.grade) for r in sems['2025/2026']['results']], [('CSN111', 'BC')])
        self.assertEqual(sems['2025/2026']['level'], self.nd2)

    def test_results_sheet_shows_resit_under_current_level_only(self):
        self.post_scores(self.nd1_course, self.s2, {self.promoted: ('30', '30'), self.new_intake: ('20', '40')})
        sheet = lambda level: [
            (r['student'].user.id_number, r['passed']) for r in self.client.get(
                reverse('accounts:exam_officer_results_sheet'),
                {'session': self.s2.id, 'department': self.nd_dept.id, 'level': level.id}).context['student_results']]
        self.assertEqual(sheet(self.nd2), [('LCE/ND/CSN/24/0001', 'CSN111(BC)')])
        self.assertEqual(sheet(self.nd1), [('LCE/ND/CSN/25/0002', 'CSN111(BC)')])

    def test_course_list_not_complete_until_juniors_have_scores_too(self):
        url = reverse('accounts:exam_officer_select_course')
        get_row = lambda: self.client.get(url, {'session': self.s2.id, 'q': 'CSN111'}).context['course_data'][0]
        row = get_row()
        self.assertEqual((row['total_eligible'], row['results_done'], row['is_complete']), (1, 0, False))
        self.post_scores(self.nd1_course, self.s2, {self.promoted: ('30', '30')})
        row = get_row()
        self.assertEqual((row['total_eligible'], row['results_done'], row['is_complete']), (2, 1, False))
        self.post_scores(self.nd1_course, self.s2, {self.new_intake: ('20', '40')})
        self.assertTrue(get_row()['is_complete'])

    def test_abandoned_carryover_does_not_block_completion_of_old_sessions(self):
        row = self.client.get(reverse('accounts:exam_officer_select_course'),
                              {'session': self.s3.id, 'q': 'CSN111'}).context['course_data'][0]
        self.assertEqual(row['results_done'], 0)
        self.assertFalse(row['is_complete'])

    @override_settings(STAFF_RESULT_UPLOAD_ENABLED=True)
    def test_assigned_staff_see_carryovers_too(self):
        staff_user = User.objects.create_user(username='lecturer', password='x', user_type='staff', is_verified=True)
        CourseStaffAssignment.objects.create(staff=StaffProfile.objects.get(user=staff_user), course=self.nd1_course, assigned_by=self.officer)
        self.client.force_login(staff_user)
        url = reverse('accounts:staff_upload_result', args=[self.nd1_course.id])
        rows = {r['student'].user.id_number: r for r in self.client.get(url, {'session': self.s2.id}).context['students_data']}
        self.assertTrue(rows['LCE/ND/CSN/24/0001']['is_carryover'])
        self.client.post(url + f'?session={self.s2.id}', {f'test_{self.promoted.id}': '30', f'exam_{self.promoted.id}': '30'})
        self.assertEqual(Result.objects.get(student=self.promoted, course=self.nd1_course, academic_session=self.s2).level, self.nd2)

    def test_query_count_does_not_grow_with_carryovers(self):
        from django.db import connection
        from django.test.utils import CaptureQueriesContext
        with CaptureQueriesContext(connection) as few:
            self.client.get(self.upload_url(self.nd1_course), {'session': self.s2.id})
        for i in range(12):
            s = self.nd_student(f'LCE/ND/CSN/24/{i+200:04d}', 'Carry', str(i), self.nd2, self.s2)
            self.fail(s, self.nd1_course, self.s1, self.nd1, 5, 10)
        with CaptureQueriesContext(connection) as many:
            response = self.client.get(self.upload_url(self.nd1_course), {'session': self.s2.id})
        self.assertEqual(len(response.context['students_data']), 14)
        self.assertEqual(len(few), len(many))

    def test_first_attempt_outside_cohort_keeps_course_level_when_edited(self):
        extra = Course.objects.create(code='CSN121', title='Extra', credits=2, semester='second', academic_session=self.s2)
        CourseOffering.objects.create(course=extra, department=self.nd_dept, level=self.nd1)
        CourseRegistration.objects.create(student=self.promoted, course=extra, academic_session=self.s2, status='registered')
        self.post_scores(extra, self.s2, {self.promoted: ('5', '10')})          # first attempt, an F
        self.post_scores(extra, self.s2, {self.promoted: ('6', '12')})          # edited
        self.assertEqual(Result.objects.get(student=self.promoted, course=extra).level, self.nd1)

    def test_graduated_student_can_still_sit_an_old_failed_course(self):
        # promoted is at the final ND level; 2026/2027 is now the active session and they never wrote CSN111 again
        self.s3.is_active = True
        self.s3.save()
        rows = self.rows(self.nd1_course, self.s3)
        self.assertEqual(set(rows), {'LCE/ND/CSN/24/0001'})
        self.assertEqual((rows['LCE/ND/CSN/24/0001']['is_carryover'], rows['LCE/ND/CSN/24/0001']['failed_in']), (True, '2024/2025'))
        self.post_scores(self.nd1_course, self.s3, {self.promoted: ('30', '30')})
        resit = Result.objects.get(student=self.promoted, course=self.nd1_course, academic_session=self.s3)
        self.assertEqual((resit.level, resit.grade), (self.nd2, 'BC'))
        self.assertEqual(SemesterGPA.objects.get(student=self.promoted, academic_session=self.s3).level, self.nd2)


class OutstandingCoursesReportTests(TestCase):
    make_student = classmethod(StudentResultsTests.make_student.__func__)
    nd_student = classmethod(PastSessionResultUploadTests.nd_student.__func__)
    upload_url = PastSessionResultUploadTests.upload_url
    post_scores = PastSessionResultUploadTests.post_scores
    fail = CarryoverResultTests.fail
    url = reverse('accounts:exam_officer_outstanding_courses')

    @classmethod
    def setUpTestData(cls):
        PastSessionResultUploadTests.setUpTestData.__func__(cls)
        cls.s0 = make_session('2023/2024', 2023)
        # promoted: ND2 (final level) now, failed CSN111 in 2024/2025 and never passed it
        cls.fail(cls.promoted, cls.nd1_course, cls.s1, cls.nd1, 10, 20)
        # new_intake: ND1, failed CSN111 this session (not final level)
        cls.fail(cls.new_intake, cls.nd1_course, cls.s2, cls.nd1, 5, 10)
        # older: ND2, failed CSN211 in 2023/2024, passed it in 2024/2025 -> cleared
        cls.fail(cls.older, cls.nd2_course, cls.s0, cls.nd2, 5, 10)
        cls.fail(cls.older, cls.nd2_course, cls.s1, cls.nd2, 30, 40)

    def setUp(self):
        self.client.force_login(self.officer)

    def get(self, **params):
        return self.client.get(self.url, params)

    def ids(self, response):
        return [r['student'].user.id_number for r in response.context['page_obj']]

    def test_default_shows_only_students_still_owing(self):
        response = self.get()
        self.assertEqual(self.ids(response), ['LCE/ND/CSN/24/0001', 'LCE/ND/CSN/25/0002'])
        self.assertEqual((response.context['total_students'], response.context['total_courses'], response.context['final_students']), (2, 2, 1))
        promoted = response.context['page_obj'][0]
        self.assertEqual([(c['course'].code, c['failed_in'], c['cleared_in']) for c in promoted['courses']], [('CSN111', ['2024/2025'], None)])
        self.assertContains(response, 'failed 2024/2025')
        self.assertContains(response, 'Final level')

    def test_cleared_view_shows_failed_then_passed(self):
        response = self.get(show='cleared')
        self.assertEqual(self.ids(response), ['LCE/ND/CSN/23/0003'])
        course = response.context['page_obj'][0]['courses'][0]
        self.assertEqual((course['failed_in'], course['cleared_in']), (['2023/2024'], '2024/2025'))

    def test_all_view_shows_every_failed_course_across_the_years(self):
        response = self.get(show='all')
        self.assertEqual(sorted(self.ids(response)), ['LCE/ND/CSN/23/0003', 'LCE/ND/CSN/24/0001', 'LCE/ND/CSN/25/0002'])
        self.assertContains(response, 'failed 2023/2024 &middot; passed 2024/2025')

    def test_graduated_student_who_has_not_resat_shows_as_owing_at_final_level(self):
        response = self.get(finalists='1')
        self.assertEqual(self.ids(response), ['LCE/ND/CSN/24/0001'])
        self.assertTrue(response.context['page_obj'][0]['is_final'])

    def test_resit_pass_moves_student_out_of_owing(self):
        self.post_scores(self.nd1_course, self.s2, {self.promoted: ('30', '30')})
        self.assertEqual(self.ids(self.get()), ['LCE/ND/CSN/25/0002'])
        cleared = self.get(show='cleared')
        self.assertIn('LCE/ND/CSN/24/0001', self.ids(cleared))
        row = next(r for r in cleared.context['page_obj'] if r['student'] == self.promoted)
        self.assertEqual(row['courses'][0]['cleared_in'], '2025/2026')
        self.assertContains(cleared, 'passed 2025/2026')

    def test_failed_resit_keeps_student_owing_and_lists_both_attempts(self):
        self.post_scores(self.nd1_course, self.s2, {self.promoted: ('5', '10')})
        row = next(r for r in self.get().context['page_obj'] if r['student'] == self.promoted)
        self.assertEqual(row['courses'][0]['failed_in'], ['2024/2025', '2025/2026'])

    def test_filters(self):
        self.assertEqual(self.ids(self.get(department=self.nd_dept.id)), ['LCE/ND/CSN/24/0001', 'LCE/ND/CSN/25/0002'])
        self.assertEqual(self.ids(self.get(level=self.nd1.id)), ['LCE/ND/CSN/25/0002'])
        self.assertEqual(self.ids(self.get(session=self.s1.id)), ['LCE/ND/CSN/24/0001'])
        self.assertEqual(self.ids(self.get(q='promoted')), ['LCE/ND/CSN/24/0001'])
        self.assertEqual(self.ids(self.get(q='CSN/25')), ['LCE/ND/CSN/25/0002'])
        self.assertEqual(self.ids(self.get(show='nonsense')), ['LCE/ND/CSN/24/0001', 'LCE/ND/CSN/25/0002'])

    def test_multiple_failed_courses_listed_together(self):
        self.fail(self.promoted, self.nd2_course, self.s2, self.nd2, 5, 10)
        row = next(r for r in self.get().context['page_obj'] if r['student'] == self.promoted)
        self.assertEqual([c['course'].code for c in row['courses']], ['CSN111', 'CSN211'])
        self.assertEqual(self.get().context['total_courses'], 3)

    def test_only_officers_own_programmes(self):
        nce_officer = User.objects.create_user(username='examnce', password='x', user_type='exam_officer', is_verified=True)
        ExamOfficerProfile.objects.update_or_create(user=nce_officer, defaults=dict(staff_id='EXO-NCE', can_manage_nce=True))
        self.client.force_login(nce_officer)
        self.assertEqual(self.ids(self.get(show='all')), [])

    def test_query_count_does_not_grow(self):
        from django.db import connection
        from django.test.utils import CaptureQueriesContext
        with CaptureQueriesContext(connection) as few:
            self.get(show='all')
        for i in range(15):
            s = self.nd_student(f'LCE/ND/CSN/24/{i+300:04d}', 'Many', str(i), self.nd2, self.s2)
            self.fail(s, self.nd1_course, self.s1, self.nd1, 5, 10)
            self.fail(s, self.nd2_course, self.s2, self.nd2, 5, 10)
        with CaptureQueriesContext(connection) as many:
            response = self.get(show='all')
        self.assertEqual(response.context['total_students'], 18)
        self.assertEqual(len(few), len(many))

    def test_non_officers_blocked_and_sidebar_link(self):
        self.assertContains(self.client.get(reverse('accounts:exam_officer_dashboard')), self.url)
        for user in [self.promoted.user, User.objects.create_user(username='st', password='x', user_type='staff', is_verified=True)]:
            self.client.force_login(user)
            self.assertEqual(self.get().status_code, 302)

    @override_settings(DEBUG=False)
    def test_renders_with_debug_off(self):
        self.assertEqual(self.get(show='all').status_code, 200)


class BursarOtherFeesTests(TestCase):
    other_url = reverse('accounts:bursar_other_fees')
    fee_url = reverse('accounts:bursar_fee_structure')

    @classmethod
    def setUpTestData(cls):
        from .models import BursarProfile, OtherFee, FeeStructure
        cls.s1 = make_session('2025/2026', 2025, active=True)
        cls.s2 = make_session('2026/2027', 2026)
        cls.edu = Faculty.objects.create(name='Faculty of Education', short_name='FOE', programme_type='degree')
        cls.sci = Faculty.objects.create(name='Faculty of Science', short_name='FOS', programme_type='degree')
        cls.admin_fac = Faculty.objects.create(name='Central Administration', short_name='ADMIN', programme_type='degree')
        cls.nd_fac = Faculty.objects.create(name='Diploma Studies', short_name='DS', programme_type='nd')
        cls.bed = Department.objects.create(faculty=cls.edu, name='Biology Education', short_name='BED')
        cls.hed = Department.objects.create(faculty=cls.edu, name='Health Education', short_name='HED')
        cls.csc = Department.objects.create(faculty=cls.sci, name='Computer Science', short_name='CSC')
        cls.nd_dept = Department.objects.create(faculty=cls.nd_fac, name='Diploma Public Health', short_name='DPH')
        cls.l100 = Level.objects.create(name='100', display_name='100 Level', order=101, programme_type='degree')
        cls.l200 = Level.objects.create(name='200', display_name='200 Level', order=102, programme_type='degree')
        cls.app_deg = Level.objects.create(name='APP_DEG', display_name='Applicant Degree', order=103, programme_type='degree')
        cls.nd1 = Level.objects.get(name='ND1')
        cls.bursar = User.objects.create_user(username='bursar', password='x', user_type='bursar', is_verified=True)
        BursarProfile.objects.create(user=cls.bursar, staff_id='BUR-1')

    def setUp(self):
        self.client.force_login(self.bursar)

    def fee_form(self, **overrides):
        data = dict(name='Student Handbook', amount='3000', academic_session=self.s2.id, programme_type='',
                    department='', level='', is_compulsory='on')
        data.update(overrides)
        return data

    # --- other fees ---

    def test_add_fee_for_everyone(self):
        from .models import OtherFee
        response = self.client.post(self.other_url, self.fee_form(), follow=True)
        self.assertContains(response, 'Added Student Handbook (2026/2027).')
        fee = OtherFee.objects.get()
        self.assertEqual((fee.name, fee.amount, fee.academic_session, fee.programme_type, fee.department, fee.level, fee.is_compulsory),
                         ('Student Handbook', Decimal('3000.00'), self.s2, '', None, None, True))
        self.assertEqual(fee.applies_to, 'All programmes / all departments / all levels')

    def test_add_scoped_and_optional_fee(self):
        from .models import OtherFee
        data = self.fee_form(name='SIWES Registration', amount='15000', programme_type='degree', level=self.l200.id)
        del data['is_compulsory']
        self.client.post(self.other_url, data)
        fee = OtherFee.objects.get()
        self.assertEqual((fee.programme_type, fee.level, fee.is_compulsory), ('degree', self.l200, False))
        self.assertEqual(fee.applies_to, 'Degree / all departments / 200 Level')

    def test_same_fee_updates_instead_of_duplicating(self):
        from .models import OtherFee
        self.client.post(self.other_url, self.fee_form())
        response = self.client.post(self.other_url, self.fee_form(name='student handbook', amount='3500'), follow=True)
        self.assertContains(response, 'Updated student handbook (2026/2027).')
        self.assertEqual(OtherFee.objects.count(), 1)
        self.assertEqual(OtherFee.objects.get().amount, Decimal('3500.00'))

    def test_different_group_or_session_makes_a_new_fee(self):
        from .models import OtherFee
        self.client.post(self.other_url, self.fee_form())
        self.client.post(self.other_url, self.fee_form(level=self.l100.id))
        self.client.post(self.other_url, self.fee_form(academic_session=self.s1.id))
        self.assertEqual(OtherFee.objects.count(), 3)

    def test_bad_amounts_rejected(self):
        from .models import OtherFee
        for bad in ['0', '-5', 'abc', '', 'NaN', 'Infinity', '100000000', '1e9']:
            with self.subTest(amount=bad):
                response = self.client.post(self.other_url, self.fee_form(amount=bad), follow=True)
                self.assertContains(response, 'Enter a valid fee amount.')
        self.assertFalse(OtherFee.objects.exists())

    def test_amount_with_commas_and_extra_decimals(self):
        from .models import OtherFee
        self.client.post(self.other_url, self.fee_form(amount='12,500'))
        self.client.post(self.other_url, self.fee_form(name='Odd', amount='99.999'))
        self.assertEqual(sorted(OtherFee.objects.values_list('amount', flat=True)), [Decimal('100.00'), Decimal('12500.00')])

    def test_name_and_session_required(self):
        from .models import OtherFee
        self.assertContains(self.client.post(self.other_url, self.fee_form(name='  '), follow=True), 'Enter the fee name')
        self.assertContains(self.client.post(self.other_url, self.fee_form(name='x' * 121), follow=True), 'Enter the fee name')
        self.assertContains(self.client.post(self.other_url, self.fee_form(academic_session=''), follow=True), 'Choose a session.')
        self.assertContains(self.client.post(self.other_url, self.fee_form(academic_session='99999'), follow=True), 'Choose a session.')
        self.assertFalse(OtherFee.objects.exists())

    def test_scope_must_make_sense(self):
        from .models import OtherFee
        cases = [
            (dict(programme_type='degree', department=self.nd_dept.id), 'is not a Degree department'),
            (dict(programme_type='degree', level=self.nd1.id), 'is not a Degree level'),
            (dict(department=self.bed.id, level=self.nd1.id), 'does not belong to Biology Education'),
            (dict(programme_type='bogus'), 'Choose a valid programme.'),
            (dict(department='99999'), 'Choose a valid department.'),
            (dict(level='99999'), 'Choose a valid level.'),
            (dict(level=self.app_deg.id), 'Choose a valid level.'),
        ]
        for extra, message in cases:
            with self.subTest(extra=extra):
                self.assertContains(self.client.post(self.other_url, self.fee_form(**extra), follow=True), message)
        self.assertFalse(OtherFee.objects.exists())

    def test_delete_needs_post(self):
        from .models import OtherFee
        self.client.post(self.other_url, self.fee_form())
        fee = OtherFee.objects.get()
        url = reverse('accounts:bursar_delete_other_fee', args=[fee.id])
        self.client.get(url)
        self.assertTrue(OtherFee.objects.exists())
        self.assertContains(self.client.post(url, follow=True), 'Removed Student Handbook (2026/2027).')
        self.assertFalse(OtherFee.objects.exists())

    def test_list_defaults_to_current_session_and_can_show_all(self):
        from .models import OtherFee
        OtherFee.objects.create(name='Now', amount=1, academic_session=self.s1)
        OtherFee.objects.create(name='Next', amount=2, academic_session=self.s2)
        names = lambda **p: sorted(f.name for f in self.client.get(self.other_url, p).context['fees'])
        self.assertEqual(names(), ['Now'])
        self.assertEqual(names(session=self.s2.id), ['Next'])
        self.assertEqual(names(session='all'), ['Next', 'Now'])

    def test_only_bursar_can_use_the_pages(self):
        from .models import OtherFee
        OtherFee.objects.create(name='Keep', amount=1, academic_session=self.s1)
        fee = OtherFee.objects.get()
        staff = User.objects.create_user(username='st', password='x', user_type='staff', is_verified=True)
        officer = User.objects.create_user(username='eo', password='x', user_type='exam_officer', is_verified=True)
        for user in [None, staff, officer]:
            if user:
                self.client.force_login(user)
            else:
                self.client.logout()
            self.assertEqual(self.client.get(self.other_url).status_code, 302)
            self.client.post(self.other_url, self.fee_form())
            self.client.post(reverse('accounts:bursar_delete_other_fee', args=[fee.id]))
            self.client.post(self.fee_url, dict(action='faculty'))
        self.assertEqual(list(OtherFee.objects.values_list('name', flat=True)), ['Keep'])

    def test_sidebar_link_and_debug_off(self):
        self.assertContains(self.client.get(reverse('accounts:bursar_dashboard')), self.other_url)
        with override_settings(DEBUG=False):
            self.assertEqual(self.client.get(self.other_url).status_code, 200)
            self.assertEqual(self.client.get(self.fee_url).status_code, 200)

    # --- set a fee for a whole faculty ---

    def faculty_form(self, **overrides):
        data = dict(action='faculty', academic_session=self.s2.id, faculty=self.edu.id, amount='60000',
                    levels=[self.l100.id, self.l200.id])
        data.update(overrides)
        return data

    def test_faculty_fee_covers_every_department_and_level(self):
        from .models import FeeStructure
        response = self.client.post(self.fee_url, self.faculty_form(), follow=True)
        self.assertContains(response, '60,000.00 for 2 department(s) x 2 level(s) in Faculty of Education (2026/2027).')
        rows = FeeStructure.objects.filter(academic_session=self.s2)
        self.assertEqual(rows.count(), 4)
        self.assertEqual({(r.department.short_name, r.level.name, r.amount) for r in rows},
                         {(d, l, Decimal('60000.00')) for d in ('BED', 'HED') for l in ('100', '200')})
        self.assertFalse(FeeStructure.objects.filter(department=self.csc).exists())

    def test_faculty_fee_updates_existing_without_duplicates(self):
        from .models import FeeStructure
        FeeStructure.objects.create(academic_session=self.s2, department=self.bed, level=self.l100, amount=1)
        self.client.post(self.fee_url, self.faculty_form(levels=[self.l100.id]))
        self.client.post(self.fee_url, self.faculty_form(levels=[self.l100.id], amount='65000'))
        rows = FeeStructure.objects.filter(academic_session=self.s2)
        self.assertEqual(rows.count(), 2)
        self.assertEqual({r.amount for r in rows}, {Decimal('65000.00')})

    def test_faculty_fee_rejects_bad_requests_and_saves_nothing(self):
        from .models import FeeStructure
        empty_faculty = Faculty.objects.create(name='Faculty of Arts', short_name='FOA', programme_type='degree')
        cases = [
            (dict(levels=[self.nd1.id]), 'Tick only its own levels.'),
            (dict(levels=[self.l100.id, self.nd1.id]), 'Tick only its own levels.'),
            (dict(levels=[]), 'Tick at least one level.'),
            (dict(levels=[self.app_deg.id]), 'Tick at least one level.'),
            (dict(amount='0'), 'Enter a valid fee amount.'),
            (dict(amount='abc'), 'Enter a valid fee amount.'),
            (dict(faculty=''), 'Choose a session and a faculty.'),
            (dict(academic_session='99999'), 'Choose a session and a faculty.'),
            (dict(faculty=empty_faculty.id), 'has no departments yet.'),
        ]
        for extra, message in cases:
            with self.subTest(extra=extra):
                self.assertContains(self.client.post(self.fee_url, self.faculty_form(**extra), follow=True), message)
        self.assertFalse(FeeStructure.objects.exists())

    def test_applicant_levels_never_get_a_faculty_fee(self):
        from .models import FeeStructure
        self.client.post(self.fee_url, self.faculty_form(levels=[self.l100.id, self.app_deg.id]))
        self.assertEqual({r.level for r in FeeStructure.objects.all()}, {self.l100})

    def test_page_offers_faculties_but_not_administration(self):
        response = self.client.get(self.fee_url)
        faculties = [f.name for f in response.context['available_faculties']]
        self.assertIn('Faculty of Education', faculties)
        self.assertNotIn('Central Administration', faculties)
        self.assertNotIn(self.app_deg, response.context['school_levels'])
        self.assertContains(response, 'Set a Fee for a Whole Faculty')

    def test_single_fee_form_still_works(self):
        from .models import FeeStructure
        self.client.post(self.fee_url, dict(academic_session=self.s2.id, department=self.csc.id, level=self.l100.id, amount='65000'))
        self.assertEqual(FeeStructure.objects.get().amount, 65000)


class StudentSeesOtherFeesTests(TestCase):
    url = reverse('accounts:school_fees')

    @classmethod
    def setUpTestData(cls):
        from .models import OtherFee
        cls.s1 = make_session('2025/2026', 2025, active=True)
        cls.s2 = make_session('2026/2027', 2026)
        cls.edu = Faculty.objects.create(name='Faculty of Education', short_name='FOE', programme_type='degree')
        cls.nd_fac = Faculty.objects.create(name='Diploma Studies', short_name='DS', programme_type='nd')
        cls.bed = Department.objects.create(faculty=cls.edu, name='Biology Education', short_name='BED')
        cls.hed = Department.objects.create(faculty=cls.edu, name='Health Education', short_name='HED')
        cls.dph = Department.objects.create(faculty=cls.nd_fac, name='Diploma Public Health', short_name='DPH')
        cls.l100 = Level.objects.create(name='100', display_name='100 Level', order=101, programme_type='degree')
        cls.l200 = Level.objects.create(name='200', display_name='200 Level', order=102, programme_type='degree')
        cls.nd1 = Level.objects.get(name='ND1')
        cls.deg = cls.make('LCE/DEG/BED/25/0001', 'degree', cls.edu, cls.bed, cls.l200)
        cls.nd = cls.make('LCE/ND/DPH/25/0001', 'nd', cls.nd_fac, cls.dph, cls.nd1)
        mk = lambda name, amount, session=cls.s1, **kw: OtherFee.objects.create(name=name, amount=amount, academic_session=session, **kw)
        mk('Everyone Fee', 3000)
        mk('Degree Only', 4000, programme_type='degree')
        mk('ND Only', 5000, programme_type='nd')
        mk('Level 200 Fee', 15000, programme_type='degree', level=cls.l200)
        mk('Level 100 Fee', 16000, level=cls.l100)
        mk('Health Dept Fee', 17000, department=cls.hed)
        mk('Biology Dept Fee', 18000, department=cls.bed)
        mk('Optional Fee', 2000, is_compulsory=False)
        mk('Next Session Fee', 9000, session=cls.s2)

    @classmethod
    def make(cls, sid, programme_type, faculty, dept, level):
        u = User.objects.create_user(username=sid, id_number=sid, password='x', user_type='student', first_name='A', last_name='B', is_verified=True)
        StudentProfile.objects.update_or_create(user=u, defaults=dict(
            programme_type=programme_type, gender='F', faculty=faculty, department=dept, program=programme_type,
            admission_year='2025', current_level=level, current_session=cls.s1, state_of_origin='Taraba', local_government='Jalingo'))
        return StudentProfile.objects.get(user=u)

    def names(self, student):
        self.client.force_login(student.user)
        return [f.name for f in self.client.get(self.url).context['other_fees']]

    def test_each_student_sees_only_the_fees_that_apply(self):
        self.assertEqual(sorted(self.names(self.deg)),
                         ['Biology Dept Fee', 'Degree Only', 'Everyone Fee', 'Level 200 Fee', 'Optional Fee'])
        self.assertEqual(sorted(self.names(self.nd)), ['Everyone Fee', 'ND Only', 'Optional Fee'])

    def test_compulsory_listed_first_and_totalled(self):
        self.client.force_login(self.deg.user)
        response = self.client.get(self.url)
        fees = response.context['other_fees']
        self.assertEqual([f.is_compulsory for f in fees], [True, True, True, True, False])
        self.assertEqual(response.context['other_fees_total'], Decimal('3000') + Decimal('4000') + Decimal('15000') + Decimal('18000'))
        self.assertContains(response, 'Other Fees &mdash; 2025/2026')
        self.assertContains(response, 'Level 200 Fee')
        self.assertNotContains(response, 'Next Session Fee')
        self.assertNotContains(response, 'Health Dept Fee')

    def test_only_current_session_fees_show(self):
        self.s2.is_active = True
        self.s2.save()
        self.assertEqual(self.names(self.deg), ['Next Session Fee'])

    def test_no_section_when_nothing_applies(self):
        from .models import OtherFee
        OtherFee.objects.all().delete()
        self.client.force_login(self.deg.user)
        response = self.client.get(self.url)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.context['other_fees'], [])
        self.assertNotContains(response, 'Other Fees &mdash;')

    def test_query_count_does_not_grow_with_fees(self):
        from .models import OtherFee
        from django.db import connection
        from django.test.utils import CaptureQueriesContext
        self.client.force_login(self.deg.user)
        with CaptureQueriesContext(connection) as few:
            self.client.get(self.url)
        for i in range(15):
            OtherFee.objects.create(name=f'Extra {i}', amount=100, academic_session=self.s1, department=self.bed)
        with CaptureQueriesContext(connection) as many:
            response = self.client.get(self.url)
        self.assertEqual(len(response.context['other_fees']), 20)
        self.assertEqual(len(few), len(many))

    @override_settings(DEBUG=False)
    def test_renders_with_debug_off(self):
        self.client.force_login(self.nd.user)
        self.assertContains(self.client.get(self.url), 'ND Only')


class FeePaymentTests(TestCase):
    """School fees and each other fee are paid separately, each with its own receipt."""
    pay_school = reverse('accounts:initiate_payment')
    pay_other = reverse('accounts:initiate_other_fee_payment')
    fees_page = reverse('accounts:school_fees')

    @classmethod
    def setUpTestData(cls):
        from .models import OtherFee, FeeStructure
        cls.s1 = make_session('2026/2027', 2026, active=True)
        cls.edu = Faculty.objects.create(name='Faculty of Education', short_name='FOE', programme_type='degree')
        cls.nd_fac = Faculty.objects.create(name='Diploma Studies', short_name='DS', programme_type='nd')
        cls.bed = Department.objects.create(faculty=cls.edu, name='Biology Education', short_name='BED')
        cls.dph = Department.objects.create(faculty=cls.nd_fac, name='Diploma Public Health', short_name='DPH')
        cls.l200 = Level.objects.create(name='200', display_name='200 Level', order=102, programme_type='degree')
        cls.nd1 = Level.objects.get(name='ND1')
        cls.student = cls.make('LCE/DEG/BED/25/0001', 'ada@example.com', 'degree', cls.edu, cls.bed, cls.l200)
        cls.other_student = cls.make('LCE/DEG/BED/25/0002', 'bola@example.com', 'degree', cls.edu, cls.bed, cls.l200)
        cls.no_email = cls.make('LCE/DEG/BED/25/0003', '', 'degree', cls.edu, cls.bed, cls.l200)
        cls.nd_student = cls.make('LCE/ND/DPH/25/0001', 'nd@example.com', 'nd', cls.nd_fac, cls.dph, cls.nd1)
        FeeStructure.objects.create(academic_session=cls.s1, department=cls.bed, level=cls.l200, amount=Decimal('60000'))
        cls.handbook = OtherFee.objects.create(name='Students Handbook', amount=Decimal('3000'), academic_session=cls.s1)
        cls.ego = OtherFee.objects.create(name='Ego Exam Fee', amount=Decimal('7500.50'), academic_session=cls.s1, programme_type='degree')
        cls.optional = OtherFee.objects.create(name='Sports Fee', amount=Decimal('1000'), academic_session=cls.s1, is_compulsory=False)
        cls.nd_only = OtherFee.objects.create(name='ND Lab Fee', amount=Decimal('2000'), academic_session=cls.s1, programme_type='nd')

    @classmethod
    def make(cls, sid, email, programme_type, faculty, dept, level):
        u = User.objects.create_user(username=sid, id_number=sid, password='x', user_type='student', first_name='Ada', last_name='Eze',
                                     email=email, is_verified=True)
        StudentProfile.objects.update_or_create(user=u, defaults=dict(
            programme_type=programme_type, gender='F', faculty=faculty, department=dept, program=programme_type,
            admission_year='2026', current_level=level, current_session=cls.s1, state_of_origin='Taraba', local_government='Jalingo'))
        return StudentProfile.objects.get(user=u)

    def setUp(self):
        self.client.force_login(self.student.user)

    def paystack(self, **verify):
        """Stand-in for Paystack: init always succeeds, verify returns what the test says."""
        from unittest import mock
        post = mock.patch('accounts.views.requests.post')
        get = mock.patch('accounts.views.requests.get')
        post_m, get_m = post.start(), get.start()
        self.addCleanup(post.stop); self.addCleanup(get.stop)
        post_m.return_value.json.return_value = {'status': True, 'data': {'authorization_url': 'https://paystack.test/pay'}}
        payload = {'status': True, 'data': {'status': 'success', 'reference': 'x', 'amount': 0, 'currency': 'NGN'}}
        payload['data'].update(verify)
        get_m.return_value.json.return_value = payload
        return post_m, get_m

    def start_other(self, fee):
        return self.client.post(self.pay_other, json.dumps({'fee_id': fee.id}), content_type='application/json')

    def pay(self, reference, kobo):
        _, get_m = self.paystack(amount=kobo, reference=reference)
        return self.client.get(reverse('accounts:verify_payment', args=[reference]), follow=True)

    # --- school fees: server decides the amount ---

    def test_school_fee_amount_comes_from_the_fee_structure_not_the_browser(self):
        post_m, _ = self.paystack()
        response = self.client.post(self.pay_school, json.dumps({'amount': '1'}), content_type='application/json')
        self.assertEqual(response.status_code, 200)
        self.assertEqual(post_m.call_args.kwargs['json']['amount'], 6000000)
        tx = PaymentTransaction.objects.get()
        self.assertEqual((tx.payment_type, tx.amount, tx.status, tx.other_fee), ('school_fees', Decimal('60000.00'), 'pending', None))

    def test_school_fee_needs_a_fee_and_an_email(self):
        post_m, _ = self.paystack()
        self.client.force_login(self.nd_student.user)                       # no school fee set for ND 1
        self.assertContains(self.client.post(self.pay_school, '{}', content_type='application/json'), 'No school fee', status_code=400)
        self.client.force_login(self.no_email.user)
        self.assertContains(self.client.post(self.pay_school, '{}', content_type='application/json'), 'Add your email', status_code=400)
        self.assertFalse(PaymentTransaction.objects.exists())
        post_m.assert_not_called()

    def test_paystack_down_does_not_create_a_payment(self):
        import requests
        post_m, _ = self.paystack()
        post_m.side_effect = requests.ConnectionError()
        response = self.client.post(self.pay_school, '{}', content_type='application/json')
        self.assertContains(response, 'Could not reach the payment service', status_code=400)
        self.assertFalse(PaymentTransaction.objects.exists())

    # --- other fees: one at a time ---

    def test_other_fee_payment_is_started_for_that_fee_only(self):
        post_m, _ = self.paystack()
        self.assertEqual(self.start_other(self.ego).status_code, 200)
        self.assertEqual(post_m.call_args.kwargs['json']['amount'], 750050)
        tx = PaymentTransaction.objects.get()
        self.assertEqual((tx.payment_type, tx.amount, tx.description, tx.other_fee, tx.status, tx.session),
                         ('other', Decimal('7500.50'), 'Ego Exam Fee', self.ego, 'pending', '2026/2027'))
        self.assertTrue(tx.reference.startswith('OF-'))

    def test_a_fee_that_is_not_theirs_cannot_be_paid(self):
        post_m, _ = self.paystack()
        for fee_id in [self.nd_only.id, 99999, 'abc', None]:
            with self.subTest(fee=fee_id):
                response = self.client.post(self.pay_other, json.dumps({'fee_id': fee_id}), content_type='application/json')
                self.assertEqual(response.status_code, 404)
        self.assertEqual(self.client.post(self.pay_other, 'not json', content_type='application/json').status_code, 400)
        self.assertEqual(self.client.get(self.pay_other).status_code, 405)
        self.assertFalse(PaymentTransaction.objects.exists())
        post_m.assert_not_called()

    def test_next_session_fee_cannot_be_paid_yet(self):
        from .models import OtherFee
        future = OtherFee.objects.create(name='Later', amount=5, academic_session=make_session('2027/2028', 2027))
        self.paystack()
        self.assertEqual(self.start_other(future).status_code, 404)

    def test_paid_fee_cannot_be_paid_twice_but_other_fees_still_can(self):
        self.paystack()
        self.start_other(self.handbook)
        self.pay(PaymentTransaction.objects.get().reference, 300000)
        post_m, _ = self.paystack()
        self.assertContains(self.start_other(self.handbook), 'already paid', status_code=400)
        self.assertEqual(self.start_other(self.ego).status_code, 200)
        self.assertEqual(PaymentTransaction.objects.filter(status='pending').count(), 1)

    def test_a_failed_attempt_can_be_retried(self):
        self.paystack()
        self.start_other(self.handbook)
        ref = PaymentTransaction.objects.get().reference
        self.paystack(status='abandoned')
        self.client.get(reverse('accounts:verify_payment', args=[ref]))
        self.assertEqual(PaymentTransaction.objects.get().status, 'failed')
        self.assertEqual(self.start_other(self.handbook).status_code, 200)

    # --- verification ---

    def test_paying_each_fee_gives_each_its_own_receipt(self):
        self.paystack()
        paid = {}
        for fee, kobo in [(self.handbook, 300000), (self.ego, 750050)]:
            self.start_other(fee)
            ref = PaymentTransaction.objects.get(other_fee=fee).reference
            response = self.pay(ref, kobo)
            self.assertContains(response, f'Payment received: {fee.name}')
            paid[fee.name] = PaymentTransaction.objects.get(other_fee=fee)
        self.assertEqual({t.status for t in paid.values()}, {'success'})
        for name, tx in paid.items():
            receipt = self.client.get(reverse('accounts:payment_receipt', args=[tx.id]))
            self.assertContains(receipt, name)
            self.assertContains(receipt, f'NGN {tx.amount:.2f}')
            self.assertContains(receipt, '2026/2027')
        self.assertNotEqual(paid['Students Handbook'].id, paid['Ego Exam Fee'].id)

    def test_wrong_amount_is_not_accepted(self):
        self.paystack()
        self.start_other(self.ego)
        ref = PaymentTransaction.objects.get().reference
        response = self.pay(ref, 100)                                        # paid N1 instead of N7,500.50
        self.assertContains(response, 'does not match the fee')
        self.assertEqual(PaymentTransaction.objects.get().status, 'failed')
        self.assertFalse(PaymentTransaction.objects.filter(status='success').exists())

    def test_confirmed_payment_is_not_flipped_by_a_later_visit(self):
        self.paystack()
        self.start_other(self.handbook)
        ref = PaymentTransaction.objects.get().reference
        self.pay(ref, 300000)
        self.paystack(status='failed')
        self.client.get(reverse('accounts:verify_payment', args=[ref]))
        self.assertEqual(PaymentTransaction.objects.get().status, 'success')

    def test_students_cannot_confirm_each_others_payments(self):
        self.paystack()
        self.start_other(self.handbook)
        ref = PaymentTransaction.objects.get().reference
        self.client.force_login(self.other_student.user)
        self.pay(ref, 300000)
        self.assertEqual(PaymentTransaction.objects.get().status, 'pending')

    # --- the two kinds stay separate ---

    def test_paying_an_other_fee_does_not_mark_school_fees_paid(self):
        self.paystack()
        self.start_other(self.handbook)
        self.pay(PaymentTransaction.objects.get().reference, 300000)
        response = self.client.get(self.fees_page)
        self.assertFalse(response.context['has_paid'])
        self.assertContains(response, 'Pay Now with Paystack')

    def test_paying_school_fees_does_not_mark_other_fees_paid(self):
        self.paystack()
        self.client.post(self.pay_school, '{}', content_type='application/json')
        self.pay(PaymentTransaction.objects.get().reference, 6000000)
        response = self.client.get(self.fees_page)
        self.assertTrue(response.context['has_paid'])
        self.assertTrue(all(row['payment'] is None for row in response.context['other_fee_rows']))

    def test_page_shows_pay_buttons_then_paid_with_receipt(self):
        self.paystack()
        response = self.client.get(self.fees_page)
        self.assertEqual(response.content.decode().count('onclick="payOtherFee('), 3)
        self.assertEqual(response.context['other_fees_outstanding'], Decimal('3000') + Decimal('7500.50'))
        self.start_other(self.handbook)
        self.pay(PaymentTransaction.objects.get().reference, 300000)
        page = self.client.get(self.fees_page)
        tx = PaymentTransaction.objects.get()
        self.assertContains(page, reverse('accounts:payment_receipt', args=[tx.id]))
        self.assertEqual(page.content.decode().count('onclick="payOtherFee('), 2)
        self.assertEqual(page.context['other_fees_outstanding'], Decimal('7500.50'))
        self.assertContains(page, 'Students Handbook')

    def test_receipt_survives_the_bursar_removing_the_fee_and_is_private(self):
        self.paystack()
        self.start_other(self.ego)
        self.pay(PaymentTransaction.objects.get().reference, 750050)
        tx = PaymentTransaction.objects.get()
        self.ego.delete()
        tx.refresh_from_db()
        self.assertIsNone(tx.other_fee)
        self.assertContains(self.client.get(reverse('accounts:payment_receipt', args=[tx.id])), 'Ego Exam Fee')
        self.client.force_login(self.other_student.user)
        self.assertEqual(self.client.get(reverse('accounts:payment_receipt', args=[tx.id])).status_code, 302)

    def test_pending_payment_has_no_receipt(self):
        self.paystack()
        self.start_other(self.handbook)
        tx = PaymentTransaction.objects.get()
        self.assertEqual(self.client.get(reverse('accounts:payment_receipt', args=[tx.id])).status_code, 302)

    def test_bursar_sees_which_fee_was_paid(self):
        from .models import BursarProfile
        self.paystack()
        self.start_other(self.ego)
        self.pay(PaymentTransaction.objects.get().reference, 750050)
        bursar = User.objects.create_user(username='bursar', password='x', user_type='bursar', is_verified=True)
        BursarProfile.objects.create(user=bursar, staff_id='BUR-9')
        self.client.force_login(bursar)
        self.assertContains(self.client.get(reverse('accounts:bursar_payments')), 'Ego Exam Fee')
        self.assertContains(self.client.get(reverse('accounts:bursar_dashboard')), 'Ego Exam Fee')

    def test_query_count_does_not_grow_with_fees(self):
        from .models import OtherFee
        from django.db import connection
        from django.test.utils import CaptureQueriesContext
        with CaptureQueriesContext(connection) as few:
            self.client.get(self.fees_page)
        for i in range(12):
            fee = OtherFee.objects.create(name=f'Extra {i}', amount=10, academic_session=self.s1)
            if i % 2:
                PaymentTransaction.objects.create(student=self.student, payment_type='other', amount=10, reference=f'R{i}',
                                                  session='2026/2027', semester='first', status='success', other_fee=fee)
        with CaptureQueriesContext(connection) as many:
            response = self.client.get(self.fees_page)
        self.assertEqual(len(response.context['other_fee_rows']), 15)
        self.assertLessEqual(len(many) - len(few), 1)

    @override_settings(DEBUG=False)
    def test_page_renders_with_debug_off(self):
        self.assertContains(self.client.get(self.fees_page), 'Other Fees')


class BursarWithoutProfileTests(TestCase):
    def test_admin_made_bursar_gets_a_profile_and_dashboard_works(self):
        user = User.objects.create_user(username='bursar', password='x', user_type='bursar')
        self.assertFalse(BursarProfile.objects.filter(user=user).exists())
        self.client.force_login(user)
        for url in ['/accounts/bursar/dashboard/', '/accounts/bursar/payments/', '/accounts/bursar/other-fees/']:
            self.assertEqual(self.client.get(url).status_code, 200, url)
        self.assertEqual(BursarProfile.objects.get(user=user).staff_id, 'bursar')

    def test_non_bursar_is_still_refused(self):
        user = User.objects.create_user(username='stu', password='x', user_type='student')
        self.client.force_login(user)
        self.assertNotEqual(self.client.get('/accounts/bursar/dashboard/').status_code, 200)
        self.assertFalse(BursarProfile.objects.filter(user=user).exists())


class ImportStudentFormTests(TestCase):
    """The batch import must never duplicate a student or touch one already in the system."""
    HEADER = ('Timestamp,Full Name,Student ID Number,Gender,Email Address,Home Address,Phone Number,Programme,'
              'Select your Faculty,Department (Faculty of Education),Department (Faculty of Science),'
              'Department (Faculty of Arts),Department (Faculty of Management Sciences),'
              'Department (Faculty of Social Sciences),Current Level (Degree),Department (NCE),'
              'Current Level (NCE),Department (ND),Current Level (ND),Which session did you enrol?')

    @classmethod
    def setUpTestData(cls):
        from .models import Faculty
        cls.fac = Faculty.objects.create(name='Faculty of Science', programme_type='degree')
        cls.csc = Department.objects.create(faculty=cls.fac, short_name='CSC', name='Computer Science')
        cls.l200 = Level.objects.create(name='200', display_name='200 Level', order=2, programme_type='degree')
        cls.l300 = Level.objects.create(name='300', display_name='300 Level', order=3, programme_type='degree')
        cls.session = AcademicSession.objects.create(
            name='2025/2026', start_year=2025, end_year=2026, is_active=True,
            start_date='2025-09-01', end_date='2026-08-31', registration_deadline='2025-10-31')
        u = User.objects.create_user(username='old', password='x', user_type='student',
                                     first_name='Adam', last_name='Ismail', id_number='LCE/CS/24U/0024')
        p, _ = StudentProfile.objects.get_or_create(user=u)
        p.faculty, p.department, p.current_level, p.current_session = cls.fac, cls.csc, cls.l200, cls.session
        p.programme_type, p.program, p.admission_year, p.gender = 'degree', 'BSc', '2024', 'M'
        p.state_of_origin = p.local_government = ''
        p.save()

    def _run(self, rows, commit=False):
        import io, os, tempfile
        from django.core.management import call_command
        d = tempfile.mkdtemp()
        path = os.path.join(d, 'f.csv')
        with open(path, 'w', encoding='utf-8') as f:
            f.write(self.HEADER + '\n' + '\n'.join(rows) + '\n')
        out = io.StringIO()
        call_command('import_student_form', path, report=os.path.join(d, 'r.csv'), commit=commit, stdout=out)
        import csv
        return list(csv.DictReader(open(os.path.join(d, 'r.csv')))), out.getvalue()

    @staticmethod
    def row(name, sid, email, level='300 Level', dept='Computer Science', session='2025/2026'):
        return (f'12/7/2026 10:00:00,{name},{sid},Male,{email},Jalingo,08011112222,Degree,Faculty of Science,,'
                f'{dept},,,,{level},,,,,{session}')

    def test_student_account_without_a_profile_does_not_crash_the_import(self):
        orphan = User.objects.create_user(username='orphan', password='x', user_type='student', id_number='LCE/CS/24U/0099')
        StudentProfile.objects.filter(user=orphan).delete()
        rep, out = self._run([self.row('Musa Bello', 'Lce/cs/25u/0033', 'm@x.com')], commit=True)
        self.assertEqual([r['action'] for r in rep], ['NEW'])
        self.assertIn('no student profile', out)

    def test_preview_saves_nothing(self):
        rep, _ = self._run([self.row('Musa Bello', 'Lce/cs/25u/0033', 'm@x.com')])
        self.assertEqual([r['action'] for r in rep], ['NEW'])
        self.assertEqual(StudentProfile.objects.count(), 1)

    def test_commit_adds_student_with_clean_id_level_and_session(self):
        self._run([self.row('Musa Bello', 'Lce/cs/25u/33', 'm@x.com')], commit=True)
        u = User.objects.get(id_number='LCE/CS/25U/0033')
        self.assertTrue(u.check_password('LCE/CS/25U/0033'))
        p = u.studentprofile
        self.assertEqual((p.current_level, p.current_session, p.department, p.admission_year),
                         (self.l300, self.session, self.csc, '2025'))
        self.assertEqual((u.first_name, u.last_name, u.email), ('Musa', 'Bello', 'm@x.com'))

    def test_existing_student_is_skipped_and_untouched_even_if_id_case_differs(self):
        rep, _ = self._run([self.row('Adam ismail', 'Lce/cs/24u/0024', 'a@x.com')], commit=True)
        self.assertEqual(rep[0]['action'], 'EXISTS')
        self.assertIn('form says 300 level, system has 200', rep[0]['detail'])
        self.assertEqual(User.objects.filter(user_type='student').count(), 1)
        self.assertEqual(StudentProfile.objects.get().current_level, self.l200)

    def test_existing_matched_by_name_when_id_is_wrong(self):
        rep, _ = self._run([self.row('ISMAIL ADAM', 'LCE/CS/25U/0099', 'a@x.com')], commit=True)
        self.assertEqual(rep[0]['action'], 'EXISTS')
        self.assertEqual(User.objects.filter(user_type='student').count(), 1)

    def test_running_twice_does_not_duplicate(self):
        rows = [self.row('Musa Bello', 'LCE/CS/25U/0033', 'm@x.com')]
        self._run(rows, commit=True)
        rep, _ = self._run(rows, commit=True)
        self.assertEqual(rep[0]['action'], 'EXISTS')
        self.assertEqual(User.objects.filter(user_type='student').count(), 2)

    def test_repeat_submissions_use_latest(self):
        rep, _ = self._run([self.row('Musa Bello', 'LCE/CS/25U/0033', 'm@x.com', level='200 Level'),
                            self.row('Musa Bello', 'LCE/CS/25U/0033', 'm@x.com', level='300 Level')], commit=True)
        self.assertEqual(len(rep), 1)
        self.assertEqual(User.objects.get(id_number='LCE/CS/25U/0033').studentprofile.current_level, self.l300)

    def test_two_people_wanting_one_id_are_both_held_back(self):
        rep, _ = self._run([self.row('Musa Bello', 'LCE/CS/25U/0033', 'm@x.com'),
                            self.row('Ali Garba', 'LCE/CS/25U/0033', 'a@y.com')], commit=True)
        self.assertEqual([r['action'] for r in rep], ['FLAG', 'FLAG'])
        self.assertEqual(User.objects.filter(user_type='student').count(), 1)

    def test_id_belonging_to_someone_else_is_flagged_not_added(self):
        rep, _ = self._run([self.row('Totally Different', 'LCE/CS/24U/0024', 't@x.com')], commit=True)
        self.assertEqual(rep[0]['action'], 'FLAG')
        self.assertEqual(User.objects.filter(user_type='student').count(), 1)

    def test_unreadable_id_unknown_department_and_missing_level_are_flagged(self):
        rep, _ = self._run([self.row('No Id', 'SABIU BALA', 'a@x.com'),
                            self.row('No Dept', 'LCE/XX/25U/0001', 'b@x.com', dept='Underwater Basket Weaving'),
                            self.row('No Level', 'LCE/CS/25U/0002', 'c@x.com', level='')], commit=True)
        self.assertEqual([r['action'] for r in rep], ['FLAG', 'FLAG', 'FLAG'])
        self.assertEqual(User.objects.filter(user_type='student').count(), 1)


class PromoteStudentsTests(TestCase):
    def test_final_level_students_are_left_in_place_and_others_move_up(self):
        from django.core.management import call_command
        from .models import Faculty
        fac = Faculty.objects.create(name='School of Diploma', programme_type='nd')
        dept = Department.objects.create(faculty=fac, short_name='DPH', name='Diploma Public Health')
        nd1 = Level.objects.get(name='ND1')
        nd2 = Level.objects.get(name='ND2')
        old = AcademicSession.objects.create(name='2025/2026', start_year=2025, end_year=2026, is_active=False,
                                             start_date='2025-09-01', end_date='2026-08-31',
                                             registration_deadline='2025-10-31')
        new = AcademicSession.objects.create(name='2026/2027', start_year=2026, end_year=2027, is_active=True,
                                             start_date='2026-09-01', end_date='2027-08-31',
                                             registration_deadline='2026-10-31')

        def student(name, level):
            u = User.objects.create_user(username=name, password='x', user_type='student', id_number=name)
            p, _ = StudentProfile.objects.get_or_create(user=u)
            p.faculty, p.department, p.current_level, p.current_session = fac, dept, level, old
            p.programme_type, p.program, p.admission_year, p.gender = 'nd', 'BSc', '2024', 'M'
            p.state_of_origin = p.local_government = ''
            p.save()
            return p
        first, graduate = student('first', nd1), student('grad', nd2)
        call_command('promote_students', session_name='2026/2027', stdout=__import__('io').StringIO())
        first.refresh_from_db(); graduate.refresh_from_db()
        self.assertEqual((first.current_level, first.current_session), (nd2, new))
        self.assertEqual((graduate.current_level, graduate.current_session), (nd2, old))


class FixStudentDataTests(TestCase):
    def _student(self, username, id_number, year):
        from .models import Faculty
        fac, _ = Faculty.objects.get_or_create(name='Faculty of Science', defaults={'programme_type': 'degree'})
        dept, _ = Department.objects.get_or_create(faculty=fac, short_name='CSC', name='Computer Science')
        lvl, _ = Level.objects.get_or_create(name='200', defaults={'display_name': '200 Level', 'order': 2, 'programme_type': 'degree'})
        u = User.objects.create_user(username=username, password='x', user_type='student', id_number=id_number)
        p, _ = StudentProfile.objects.get_or_create(user=u)
        p.faculty, p.department, p.current_level = fac, dept, lvl
        p.programme_type, p.program, p.admission_year, p.gender = 'degree', 'BSc', year, 'M'
        p.state_of_origin = p.local_government = ''
        p.save()
        return u

    def _run(self, commit):
        import io
        from django.core.management import call_command
        call_command('fix_student_data', commit=commit, stdout=io.StringIO())

    def test_preview_changes_nothing_and_commit_fixes_letter_o_and_year(self):
        u = self._student('a', 'LCE/PU/24U/OO04', '2024')
        v = self._student('b', 'LCE/CS/24U/0010', '2026')
        self._run(False)
        u.refresh_from_db(); v.refresh_from_db()
        self.assertEqual(u.id_number, 'LCE/PU/24U/OO04')
        self.assertEqual(v.studentprofile.admission_year, '2026')
        self._run(True)
        u.refresh_from_db(); v.refresh_from_db()
        self.assertEqual(u.id_number, 'LCE/PU/24U/0004')
        self.assertEqual(v.studentprofile.admission_year, '2024')

    def test_letter_o_fix_is_skipped_when_corrected_id_is_taken(self):
        self._student('a', 'LCE/PU/24U/OO04', '2024')
        self._student('b', 'lce/pu/24u/0004', '2024')
        self._run(True)
        self.assertTrue(User.objects.filter(id_number='LCE/PU/24U/OO04').exists())

    def test_lower_case_ids_become_upper_case_and_chosen_password_is_kept(self):
        u = self._student('a', 'lce/pu/24u/0001', '2024')
        u.set_password('chosen-by-student'); u.save()
        v = self._student('b', 'lce/pu/24u/0002', '2024')
        v.set_password('lce/pu/24u/0002'); v.save()
        self._run(True)
        u.refresh_from_db(); v.refresh_from_db()
        self.assertEqual(u.id_number, 'LCE/PU/24U/0001')
        self.assertTrue(u.check_password('chosen-by-student'))
        self.assertEqual(v.id_number, 'LCE/PU/24U/0002')
        self.assertTrue(v.check_password('LCE/PU/24U/0002'))

    def test_upper_casing_is_skipped_if_it_would_clash_with_another_student(self):
        self._student('a', 'lce/pu/24u/0001', '2024')
        self._student('b', 'LCE/PU/24U/0001', '2024')
        self._run(True)
        self.assertTrue(User.objects.filter(id_number='lce/pu/24u/0001').exists())

    def test_short_numbers_are_padded_and_default_password_follows_the_id(self):
        u = self._student('a', 'LCE/CS/24U/001', '2024')
        u.set_password('LCE/CS/24U/001'); u.save()
        w = self._student('b', 'LCE/CS/24U/002', '2024')
        w.set_password('my-own-password'); w.save()
        self._run(True)
        u.refresh_from_db(); w.refresh_from_db()
        self.assertEqual(u.id_number, 'LCE/CS/24U/0001')
        self.assertTrue(u.check_password('LCE/CS/24U/0001'))
        self.assertEqual(w.id_number, 'LCE/CS/24U/0002')
        self.assertTrue(w.check_password('my-own-password'))
        self.assertFalse(w.check_password('LCE/CS/24U/0002'))

    def test_padding_skipped_when_four_digit_id_exists_and_login_still_works(self):
        a = self._student('a', 'LCE/CS/24U/001', '2024')
        a.set_password('LCE/CS/24U/001'); a.save()
        self._student('b', 'LCE/CS/24U/0001', '2024')
        self._run(True)
        a.refresh_from_db()
        self.assertEqual(a.id_number, 'LCE/CS/24U/001')
        from django.contrib.auth import authenticate
        self.assertIsNotNone(authenticate(username='LCE/CS/24U/001', password='LCE/CS/24U/001'))

    def test_padded_student_can_log_in_with_new_id(self):
        from django.contrib.auth import authenticate
        a = self._student('a', 'LCE/CS/24U/003', '2024')
        a.set_password('LCE/CS/24U/003'); a.save()
        self._run(True)
        self.assertIsNotNone(authenticate(username='LCE/CS/24U/0003', password='LCE/CS/24U/0003'))
        self.assertIsNone(authenticate(username='LCE/CS/24U/003', password='LCE/CS/24U/003'))


class RemarkColumnTests(TestCase):
    """Remark appears on the printed sheets only (the column is hidden on screen)."""
    make_student = classmethod(StudentResultsTests.make_student.__func__)
    add_result = StudentResultsTests.add_result
    seed_three_semesters = StudentResultsTests.seed_three_semesters
    unlock = StudentResultsTests.unlock

    @classmethod
    def setUpTestData(cls):
        StudentResultsTests.setUpTestData.__func__(cls)
        officer = User.objects.create_user(username='examnce2', password='x', user_type='exam_officer', is_verified=True)
        ExamOfficerProfile.objects.update_or_create(user=officer, defaults=dict(staff_id='EXO-2', can_manage_nce=True))
        cls.officer = officer

    def setUp(self):
        from django.core.cache import cache
        cache.clear()

    def test_rules(self):
        from .models import course_remark, student_remark
        self.assertEqual((course_remark('A'), course_remark('E'), course_remark('F')), ('Pass', 'Pass', 'Fail'))
        self.assertEqual(student_remark(0), 'Pass')
        self.assertEqual(student_remark(2), 'Carry over')
        self.assertEqual(student_remark(0, has_results=False), '-')
        self.assertEqual(student_remark(0, True, 'Fail'), 'Fail')
        self.assertEqual(student_remark(3, True, 'Fail'), 'Fail')
        self.assertEqual(student_remark(1, True, 'Pass'), 'Carry over')

    def test_results_sheet_remark(self):
        self.seed_three_semesters()
        nothing = self.make_student('LCE/NCE/BED/25/0050', 'New', 'Student', 'nce', self.nce2)
        self.client.force_login(self.officer)
        url = reverse('accounts:exam_officer_results_sheet')
        past = self.client.get(url, {'session': self.s1.id, 'department': self.dept.id, 'level': self.nce1.id})
        self.assertEqual(past.context['student_results'][0]['remark'], 'Pass')
        now = self.client.get(url, {'session': self.s2.id, 'department': self.dept.id, 'level': self.nce2.id})
        remarks = {r['student']: r['remark'] for r in now.context['student_results']}
        self.assertEqual(remarks[self.student], 'Carry over')
        self.assertEqual(remarks[nothing], '-')
        self.assertContains(now, 'print-col')
        self.assertContains(now, 'Remark')

    def test_gpa_sheet_remark(self):
        self.seed_three_semesters()
        failing = self.make_student('LCE/NCE/BED/25/0060', 'Fail', 'Student', 'nce', self.nce2)
        self.add_result(failing, 'BED311', 2, 5, 10, self.s2, 'first', self.nce2)
        for course in Course.objects.all():
            recalculate_gpas(course, course.academic_session)
        self.client.force_login(self.officer)
        url = reverse('accounts:exam_officer_student_gpas')
        past = self.client.get(url, {'session': self.s1.id, 'level': self.nce1.id})
        self.assertEqual(past.context['student_gpas'][self.student.id]['remark'], 'Pass')
        now = self.client.get(url, {'session': self.s2.id, 'level': self.nce2.id})
        self.assertEqual(now.context['student_gpas'][self.student.id]['remark'], 'Carry over')
        self.assertEqual(now.context['student_gpas'][failing.id]['remark'], 'Fail')
        self.assertContains(now, 'print-col')

    def test_student_own_result_statement_has_remark_per_course(self):
        self.seed_three_semesters()
        self.unlock(self.student, self.s1, self.s2)
        response = self.client.get(RESULTS_URL)
        self.assertContains(response, 'print-col')
        html = response.content.decode()
        self.assertEqual(html.count('>Fail</td>'), 1)      # BED212 only
        self.assertGreaterEqual(html.count('>Pass</td>'), 7)

    def test_course_result_and_score_sheet_print_layouts_have_remark(self):
        import pathlib
        src = pathlib.Path('templates/accounts/courses/result_upload.html').read_text()
        self.assertEqual(src.count('>REMARK</th>'), 2)     # course result list + blank score sheet
        self.assertIn("grade === 'F' ? 'Fail' : 'Pass'", src)


class MottoOnPrintoutsTests(TestCase):
    """Every page that prints the school name also carries the motto."""
    PRINTOUTS = [
        'accounts/payment_receipt.html', 'accounts/department_students.html', 'accounts/student_profile.html',
        'accounts/student_profile_pdf.html', 'accounts/student_results.html', 'accounts/courses/result_upload.html',
        'accounts/courses/registered_courses.html', 'accounts/courses/student_courses.html',
        'accounts/exam_officer/student_gpas.html', 'accounts/exam_officer/department_results_sheet.html',
        'accounts/exam_officer/print_result_codes.html', 'accounts/exam_officer/print_result_codes_table.html',
        'dashboard/student-dashboard.html', 'dashboard/applicant-dashboard.html', 'core/applicant_payment_receipt.html',
    ]

    def test_every_printout_has_the_motto_and_none_has_the_old_one(self):
        import pathlib
        for name in self.PRINTOUTS:
            src = pathlib.Path('templates', name).read_text()
            self.assertIn('Excellence and Service', src, name)
            self.assertNotIn('Centre of Excellence', src, name)
        # the course result list and the score sheet are two separate printouts in one file
        self.assertEqual(pathlib.Path('templates/accounts/courses/result_upload.html').read_text()
                         .count('Excellence and Service'), 2)


class LandingPageRealDataTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        from .models import Faculty
        cls.real = Faculty.objects.create(name='Faculty of Education', short_name='EDU', programme_type='degree')
        cls.nd = Faculty.objects.create(name='School of Diploma Studies', short_name='SDS', programme_type='nd')
        cls.admin = Faculty.objects.create(name='Central Administration', short_name='ADMIN', programme_type='degree')
        Department.objects.create(faculty=cls.real, short_name='BED', name='Biology Education')
        Department.objects.create(faculty=cls.nd, short_name='DPH', name='Diploma Public Health')
        Department.objects.create(faculty=cls.admin, short_name='SCREENING', name='Screening')
        sess = AcademicSession.objects.create(name='2026/2027', start_year=2026, end_year=2027, is_active=True,
                                              start_date='2026-09-01', end_date='2027-08-31',
                                              registration_deadline='2026-10-31')
        lvl = Level.objects.create(name='300', display_name='300 Level', order=3, programme_type='degree')
        for i in range(3):
            u = User.objects.create_user(username=f's{i}', password='x', user_type='student', id_number=f'LCE/BED/24U/000{i}')
            p, _ = StudentProfile.objects.get_or_create(user=u)
            p.faculty, p.department, p.current_level, p.current_session = cls.real, Department.objects.get(short_name='BED'), lvl, sess
            p.programme_type, p.program, p.admission_year, p.gender = 'degree', 'BEd', '2024', 'F'
            p.state_of_origin = p.local_government = ''
            p.save()
        old = AcademicSession.objects.create(name='2024/2025', start_year=2024, end_year=2025,
                                             start_date='2024-09-01', end_date='2025-08-31',
                                             registration_deadline='2024-10-31')
        g = User.objects.create_user(username='grad', password='x', user_type='student', id_number='LCE/BED/22U/0001')
        gp, _ = StudentProfile.objects.get_or_create(user=g)
        gp.faculty, gp.department, gp.current_level, gp.current_session = cls.real, Department.objects.get(short_name='BED'), lvl, old
        gp.programme_type, gp.program, gp.admission_year, gp.gender = 'degree', 'BEd', '2022', 'F'
        gp.state_of_origin = gp.local_government = ''
        gp.save()
        staff = User.objects.create_user(username='t1', password='x', user_type='staff', is_verified=True)
        StaffProfile.objects.update_or_create(user=staff, defaults=dict(
            staff_id='T1', staff_type='academic', faculty=cls.real,
            department=Department.objects.get(short_name='BED'), qualification='MSc'))

    def test_numbers_come_from_the_database_and_fake_claims_are_gone(self):
        response = self.client.get('/')
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.context['stat_students'], 3)       # not the graduate left in an old session
        self.assertEqual(response.context['stat_staff'], 1)
        self.assertEqual(response.context['stat_departments'], 2)     # Screening is not a department
        html = response.content.decode()
        self.assertIn('data-target="3"', html)
        for fake in ('Years of Excellence', 'Graduate Employment', 'data-target="95"', 'data-target="200"',
                     'fakeimg.pl', 'thousands of successful graduates', 'world-class'):
            self.assertNotIn(fake, html)

    def test_central_administration_is_not_shown_as_a_programme(self):
        names = [f.name for f in self.client.get('/').context['faculties']]
        self.assertIn('Faculty of Education', names)
        self.assertNotIn('Central Administration', names)

    def test_faculty_without_image_uses_the_school_logo(self):
        self.assertIn('lakeview.jpg', self.real.faculty_img())

    def test_empty_database_still_renders(self):
        StudentProfile.objects.all().delete()
        StaffProfile.objects.all().delete()
        self.assertEqual(self.client.get('/').status_code, 200)


class StaffSalaryTests(TestCase):
    """Salaries are bursar-only; payroll is record-only, exact, and never double-counted."""
    SAL_URL = reverse('accounts:bursar_staff_salaries')
    PAY_URL = reverse('accounts:bursar_payroll')

    @classmethod
    def setUpTestData(cls):
        from .models import Faculty
        cls.fac = Faculty.objects.create(name='Faculty of Education', short_name='EDU', programme_type='degree')
        cls.dept = Department.objects.create(faculty=cls.fac, short_name='BED', name='Biology Education')
        cls.bursar = User.objects.create_user(username='bur', password='x', user_type='bursar', is_verified=True)
        cls.ada = cls.make_staff('ada', 'STF-1', 'Ada', 'Obi')
        cls.bala = cls.make_staff('bala', 'STF-2', 'Bala', 'Musa')
        cls.gone = cls.make_staff('gone', 'STF-3', 'Gone', 'Away', active=False)
        cls.exam = User.objects.create_user(username='exo', password='x', user_type='exam_officer', is_verified=True)
        cls.student = User.objects.create_user(username='stu', password='x', user_type='student', is_verified=True)

    @classmethod
    def make_staff(cls, username, staff_id, first, last, active=True):
        u = User.objects.create_user(username=username, password='x', user_type='staff', first_name=first,
                                     last_name=last, is_verified=True, is_active=active)
        StaffProfile.objects.update_or_create(user=u, defaults=dict(
            staff_id=staff_id, staff_type='academic', faculty=cls.fac, department=cls.dept, qualification='MSc'))
        return StaffProfile.objects.get(user=u)

    def setUp(self):
        self.client.force_login(self.bursar)
        today = timezone.localdate()
        self.month = f'{today.year:04d}-{today.month:02d}'
        prev = (today.replace(day=1) - timedelta(days=1))
        self.prev_month = f'{prev.year:04d}-{prev.month:02d}'
        nxt = (today.replace(day=28) + timedelta(days=10))
        self.next_month = f'{nxt.year:04d}-{nxt.month:02d}'

    def set_salary(self, staff, amount):
        return self.client.post(self.SAL_URL, {'staff_id': staff.id, 'amount': amount})

    def pay(self, staff, month=None, method='bank'):
        return self.client.post(self.PAY_URL, {'action': 'pay', 'staff_id': staff.id, 'method': method,
                                               'month': month or self.month})

    # --- access: only the bursar ---
    def test_nobody_else_can_open_or_change_salaries(self):
        self.set_salary(self.ada, '100000')
        for user in (None, self.ada.user, self.exam, self.student):
            self.client.logout()
            if user:
                self.client.force_login(user)
            for url in (self.SAL_URL, self.PAY_URL):
                self.assertNotEqual(self.client.get(url).status_code, 200, (user, url))
            self.client.post(self.SAL_URL, {'staff_id': self.ada.id, 'amount': '1'})
            self.client.post(self.SAL_URL, {'staff_id': self.ada.id, 'action': 'remove'})
            self.client.post(self.PAY_URL, {'action': 'pay_all', 'method': 'cash', 'month': self.month})
        self.assertEqual(StaffSalary.objects.get(staff=self.ada).monthly_amount, Decimal('100000.00'))
        self.assertEqual(SalaryPayment.objects.count(), 0)

    # --- setting salaries ---
    def test_set_update_and_remove_salary(self):
        self.set_salary(self.ada, '150,000')
        s = StaffSalary.objects.get(staff=self.ada)
        self.assertEqual((s.monthly_amount, s.updated_by), (Decimal('150000.00'), self.bursar))
        self.set_salary(self.ada, '175000.50')
        self.assertEqual(StaffSalary.objects.get(staff=self.ada).monthly_amount, Decimal('175000.50'))
        self.client.post(self.SAL_URL, {'staff_id': self.ada.id, 'action': 'remove'})
        self.assertFalse(StaffSalary.objects.filter(staff=self.ada).exists())

    def test_bad_amounts_and_unknown_or_inactive_staff_are_rejected(self):
        for bad in ('', '0', '-5', 'abc', 'nan', 'inf', '1e9', '999999999', '12.345.6'):
            self.set_salary(self.ada, bad)
        self.assertFalse(StaffSalary.objects.exists())
        self.client.post(self.SAL_URL, {'staff_id': '99999', 'amount': '1000'})
        self.set_salary(self.gone, '1000')
        self.assertFalse(StaffSalary.objects.exists())

    # --- payroll ---
    def test_marking_paid_records_the_exact_salary_once(self):
        self.set_salary(self.ada, '150000')
        self.pay(self.ada, method='cash')
        self.pay(self.ada)                                    # double click / resubmit
        payment = SalaryPayment.objects.get()
        self.assertEqual((payment.amount, payment.method, payment.staff_name, payment.staff_id_number),
                         (Decimal('150000.00'), 'cash', 'Ada Obi', 'STF-1'))
        self.assertEqual((payment.recorded_by, payment.paid_on), (self.bursar, timezone.localdate()))

    def test_raising_salary_later_does_not_change_a_month_already_paid(self):
        self.set_salary(self.ada, '100000')
        self.pay(self.ada, month=self.prev_month)
        self.set_salary(self.ada, '200000')
        self.assertEqual(SalaryPayment.objects.get().amount, Decimal('100000.00'))
        response = self.client.get(self.PAY_URL, {'month': self.prev_month})
        self.assertEqual(response.context['paid_total'], Decimal('100000.00'))
        self.assertEqual(response.context['outstanding_total'], Decimal('0.00'))
        now = self.client.get(self.PAY_URL, {'month': self.month})
        self.assertEqual(now.context['outstanding_total'], Decimal('200000.00'))

    def test_cannot_pay_without_salary_with_bad_method_or_for_a_future_month(self):
        self.pay(self.ada)                                    # no salary set
        self.set_salary(self.ada, '100000')
        self.pay(self.ada, method='bitcoin')
        self.pay(self.ada, month=self.next_month)
        self.pay(self.gone)                                   # inactive staff
        self.assertEqual(SalaryPayment.objects.count(), 0)

    def test_pay_all_only_pays_active_staff_with_a_salary_and_skips_those_already_paid(self):
        self.set_salary(self.ada, '100000')
        self.set_salary(self.bala, '80000')
        StaffSalary.objects.create(staff=self.gone, monthly_amount=Decimal('50000'))
        self.pay(self.ada, method='cash')
        self.client.post(self.PAY_URL, {'action': 'pay_all', 'method': 'bank', 'month': self.month})
        self.client.post(self.PAY_URL, {'action': 'pay_all', 'method': 'bank', 'month': self.month})
        self.assertEqual(SalaryPayment.objects.count(), 2)
        self.assertEqual(SalaryPayment.objects.get(staff=self.ada).method, 'cash')       # not overwritten
        self.assertEqual(SalaryPayment.objects.get(staff=self.bala).amount, Decimal('80000.00'))
        self.assertFalse(SalaryPayment.objects.filter(staff=self.gone).exists())

    def test_undo_removes_only_that_months_record(self):
        self.set_salary(self.ada, '100000')
        self.pay(self.ada)
        self.pay(self.ada, month=self.prev_month)
        this = SalaryPayment.objects.get(year=int(self.month[:4]), month=int(self.month[5:]))
        self.client.post(self.PAY_URL, {'action': 'undo', 'payment_id': this.id, 'month': self.prev_month})
        self.assertEqual(SalaryPayment.objects.count(), 2)                              # wrong month: ignored
        self.client.post(self.PAY_URL, {'action': 'undo', 'payment_id': this.id, 'month': self.month})
        self.assertEqual(SalaryPayment.objects.count(), 1)
        self.client.post(self.PAY_URL, {'action': 'undo', 'payment_id': 'abc', 'month': self.month})

    def test_garbage_month_falls_back_to_this_month(self):
        for raw in ('', 'x', '2026-13', '2026-00', '99999-01', "2026-1'; DROP"):
            self.assertEqual(self.client.get(self.PAY_URL, {'month': raw}).status_code, 200)
        self.assertEqual(self.client.get(self.PAY_URL, {'month': 'zzz'}).context['month_value'], self.month)

    def test_staff_who_left_still_show_in_the_month_they_were_paid(self):
        StaffSalary.objects.create(staff=self.gone, monthly_amount=Decimal('50000'))
        SalaryPayment.objects.create(staff=self.gone, staff_name='Gone Away', staff_id_number='STF-3',
                                     year=int(self.prev_month[:4]), month=int(self.prev_month[5:]),
                                     amount=Decimal('50000'), method='bank', paid_on=timezone.localdate())
        response = self.client.get(self.PAY_URL, {'month': self.prev_month})
        self.assertContains(response, 'Gone Away')
        self.assertEqual(response.context['paid_total'], Decimal('50000.00'))

    def test_payment_record_survives_deleting_the_staff_account(self):
        self.set_salary(self.bala, '80000')
        self.pay(self.bala)
        self.bala.user.delete()
        payment = SalaryPayment.objects.get()
        self.assertIsNone(payment.staff)
        self.assertEqual((payment.staff_name, payment.amount), ('Bala Musa', Decimal('80000.00')))

    def test_pages_render_and_print_header_has_motto(self):
        self.set_salary(self.ada, '100000')
        response = self.client.get(self.PAY_URL)
        self.assertContains(response, 'STAFF PAYROLL')
        self.assertContains(response, 'Excellence and Service')
        self.assertContains(response, 'Ada Obi')
        self.assertContains(self.client.get(self.SAL_URL), '100,000.00')
        self.assertContains(response, '100,000.00')
        self.assertEqual(self.client.get(self.PAY_URL, {'month': self.next_month}).status_code, 200)

    def test_no_salary_appears_on_any_staff_facing_page(self):
        self.set_salary(self.ada, '123456')
        self.client.logout()
        self.client.force_login(self.ada.user)
        for name in ('dashboard:staff_dashboard', 'accounts:staff_profile', 'accounts:staff_result_courses'):
            try:
                response = self.client.get(reverse(name), follow=True)
            except Exception:
                continue
            self.assertNotContains(response, '123456')
            self.assertNotContains(response, '123,456')


class RegistrarPortalTests(TestCase):
    """The former application-manager portal, now the Registrar portal in the standard portal layout."""
    PAGES = ['accounts:app_manager_dashboard', 'accounts:app_manager_applicants_list',
             'accounts:app_manager_documents', 'accounts:app_manager_merit_list',
             'accounts:app_manager_communicate']

    @classmethod
    def setUpTestData(cls):
        from core.models import Applicant, Program
        cls.reg = User.objects.create_user(username='reg', password='Test12345!', user_type='application_manager',
                                           first_name='Rita', last_name='Registrar', is_verified=True)
        cls.student = User.objects.create_user(username='stu', password='Test12345!', user_type='student', is_verified=True)
        prog = Program.objects.create(name='Biology Education', program_type='degree')
        au = User.objects.create_user(username='app1', password='x', user_type='applicant', first_name='Amos', last_name='Applicant')
        cls.applicant = Applicant.objects.create(user=au, state='Taraba', phone_number='08011112222', programs=prog,
                                                 mode='utme', status='pending_review')

    def test_login_page_uses_the_standard_login_design_and_says_registrar(self):
        for url in ('/manager/', '/registrar/'):
            html = self.client.get(url).content.decode()
            self.assertIn('Registrar Login', html, url)
            self.assertIn('lakeview.jpg', html)                 # the logo card used by every other login
            self.assertIn('Login as', html)                     # same "Staff?" footer link as bursar/exam officer
            self.assertNotIn('Application Manager', html)
            self.assertNotIn('Administration Manager', html)

    def test_registrar_can_sign_in_and_lands_on_the_dashboard(self):
        response = self.client.post('/registrar/', {'username': 'reg', 'password': 'Test12345!'})
        self.assertRedirects(response, reverse('accounts:app_manager_dashboard'))

    def test_other_account_types_and_wrong_passwords_cannot_sign_in(self):
        self.assertEqual(self.client.post('/manager/', {'username': 'stu', 'password': 'Test12345!'}).status_code, 200)
        self.assertEqual(self.client.post('/manager/', {'username': 'reg', 'password': 'wrong'}).status_code, 200)
        self.assertNotIn('_auth_user_id', self.client.session)

    def test_every_page_renders_in_the_standard_layout_with_the_registrar_sidebar(self):
        self.client.force_login(self.reg)
        for name in self.PAGES + ['accounts:app_manager_applicant_detail']:
            args = [self.applicant.id] if name.endswith('detail') else []
            response = self.client.get(reverse(name, args=args))
            self.assertEqual(response.status_code, 200, name)
            html = response.content.decode()
            self.assertIn('id="application-sidebar-brand"', html, name)       # same sidebar as the other portals
            self.assertIn('Registrar', html, name)
            self.assertIn('Registrar Portal', html, name)                    # gradient page header
            self.assertNotIn('App Manager', html, name)
            self.assertNotIn('Application Manager', html, name)
            self.assertNotIn('from-indigo-800 to-indigo-900', html, name)    # old one-off sidebar is gone

    def test_other_users_cannot_open_registrar_pages(self):
        for user in (None, self.student):
            self.client.logout()
            if user:
                self.client.force_login(user)
            for name in self.PAGES:
                self.assertNotEqual(self.client.get(reverse(name)).status_code, 200, (user, name))


class StaffResultUploadSwitchTests(TestCase):
    """Only exam officers upload results while the staff switch is off (the default)."""
    @classmethod
    def setUpTestData(cls):
        from .models import Faculty
        cls.fac = Faculty.objects.create(name='Faculty of Education', short_name='EDU', programme_type='degree')
        cls.dept = Department.objects.create(faculty=cls.fac, short_name='BED', name='Biology Education')
        cls.course = Course.objects.create(code='BED101', title='Intro', credits=2, semester='first')
        su = User.objects.create_user(username='lect', password='x', user_type='staff', is_verified=True)
        StaffProfile.objects.update_or_create(user=su, defaults=dict(
            staff_id='L1', staff_type='academic', faculty=cls.fac, department=cls.dept, qualification='MSc'))
        cls.staff = StaffProfile.objects.get(user=su)
        CourseStaffAssignment.objects.create(staff=cls.staff, course=cls.course)   # an old assignment stays in the data
        cls.officer = User.objects.create_user(username='exo', password='x', user_type='exam_officer', is_verified=True)
        ExamOfficerProfile.objects.update_or_create(user=cls.officer, defaults=dict(staff_id='E1', can_manage_degree=True))

    def test_default_is_off(self):
        from django.conf import settings
        self.assertFalse(settings.STAFF_RESULT_UPLOAD_ENABLED)

    def test_staff_cannot_open_or_post_results_and_sidebar_hides_the_link(self):
        self.client.force_login(self.staff.user)
        for url in (reverse('accounts:staff_result_courses'),
                    reverse('accounts:staff_upload_result', args=[self.course.id])):
            self.assertRedirects(self.client.get(url), reverse('dashboard:staff_dashboard'), fetch_redirect_response=False)
            self.assertRedirects(self.client.post(url, {'test_1': '10', 'exam_1': '50'}),
                                 reverse('dashboard:staff_dashboard'), fetch_redirect_response=False)
        self.assertEqual(Result.objects.count(), 0)
        page = self.client.get(reverse('accounts:manage_courses'))
        self.assertNotContains(page, 'Upload Result')

    def test_exam_officer_cannot_assign_or_lock_staff_and_sidebar_hides_the_link(self):
        self.client.force_login(self.officer)
        dash = reverse('accounts:exam_officer_dashboard')
        before = CourseStaffAssignment.objects.count()
        for url in (reverse('accounts:exam_officer_manage_staff'),
                    reverse('accounts:exam_officer_assign_staff_course', args=[self.staff.id]),
                    reverse('accounts:exam_officer_toggle_staff_lock', args=[self.staff.id])):
            self.assertRedirects(self.client.get(url), dash, fetch_redirect_response=False)
            self.assertRedirects(self.client.post(url, {'course_ids': [self.course.id]}), dash, fetch_redirect_response=False)
        self.assertEqual(CourseStaffAssignment.objects.count(), before)
        self.staff.refresh_from_db()
        self.assertFalse(self.staff.results_locked)
        self.assertNotContains(self.client.get(dash), 'Manage Staff')

    def test_exam_officer_can_still_upload_results(self):
        self.client.force_login(self.officer)
        self.assertEqual(self.client.get(reverse('accounts:exam_officer_select_course')).status_code, 200)

    @override_settings(STAFF_RESULT_UPLOAD_ENABLED=True)
    def test_switching_it_on_brings_everything_back(self):
        self.client.force_login(self.staff.user)
        self.assertEqual(self.client.get(reverse('accounts:staff_result_courses')).status_code, 200)
        self.assertContains(self.client.get(reverse('accounts:manage_courses')), 'Upload Result')
        self.client.force_login(self.officer)
        self.assertEqual(self.client.get(reverse('accounts:exam_officer_manage_staff')).status_code, 200)
        self.assertContains(self.client.get(reverse('accounts:exam_officer_dashboard')), 'Manage Staff')

    def test_anonymous_still_goes_to_login_not_the_switch_message(self):
        response = self.client.get(reverse('accounts:staff_result_courses'))
        self.assertEqual(response.status_code, 302)
        self.assertIn('login', response.url.lower())

class LogoutGoesBackToOwnLoginTests(TestCase):
    """Logging out returns each kind of user to their own login page."""
    def test_each_user_type_lands_on_its_own_login(self):
        expected = {
            'bursar': '/bursar/', 'exam_officer': '/exam/', 'application_manager': '/manager/',
            'staff': '/staff/', 'student': '/login/',
        }
        for user_type, login_path in expected.items():
            user = User.objects.create_user(username=f'u_{user_type}', password='x', user_type=user_type, is_verified=True)
            self.client.force_login(user)
            response = self.client.get(reverse('accounts:logout'))
            self.assertRedirects(response, login_path, fetch_redirect_response=False, msg_prefix=user_type)
            self.assertNotIn('_auth_user_id', self.client.session)


class StudentIdNumberTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        from .models import Faculty
        deg = Faculty.objects.create(name='Faculty of Science', short_name='FOS', programme_type='degree')
        nd = Faculty.objects.create(name='School of Diploma', short_name='SDS', programme_type='nd')
        nce = Faculty.objects.create(name='School of NCE', short_name='SNE', programme_type='nce')
        cls.csc = Department.objects.create(faculty=deg, short_name='CSC', name='Computer Science')
        cls.bus = Department.objects.create(faculty=deg, short_name='BUS', name='Business Administration')
        cls.mth = Department.objects.create(faculty=deg, short_name='MTH', name='Mathematics')
        cls.dph = Department.objects.create(faculty=nd, short_name='DPH', name='Diploma Public Health')
        cls.ncis = Department.objects.create(faculty=nce, short_name='NCIS', name='NCE Islamic Studies')

    def test_standard_formats_for_each_programme(self):
        from .student_ids import next_student_id
        self.assertEqual(next_student_id(self.csc, 2026), 'LCE/CS/26U/0001')
        self.assertEqual(next_student_id(self.bus, 2025), 'LCE/BUA/25U/0001')
        self.assertEqual(next_student_id(self.mth, 2026), 'LCE/MTH/26U/0001')        # no special code: short name
        self.assertEqual(next_student_id(self.dph, 2026), 'LCE/DIP/PH/26/0001')
        self.assertEqual(next_student_id(self.ncis, 2026), 'LCE/NCE/ISS/26/0001')

    def test_next_number_follows_existing_ids_for_that_department_and_year_only(self):
        from .student_ids import next_student_id
        for i, n in (('a', 'LCE/CS/26U/0003'), ('b', 'lce/cs/26u/0007'), ('c', 'LCE/CS/25U/0050'),
                     ('d', 'LCE/BUA/26U/0020'), ('e', 'LCE/CS/26U/12')):
            User.objects.create_user(username=i, password='x', user_type='student', id_number=n)
        self.assertEqual(next_student_id(self.csc, 2026), 'LCE/CS/26U/0013')          # highest is 12 (3-digit style counts)
        self.assertEqual(next_student_id(self.csc, 2025), 'LCE/CS/25U/0051')
        self.assertEqual(next_student_id(self.bus, 2026), 'LCE/BUA/26U/0021')
        self.assertEqual(next_student_id(self.bus, 2027), 'LCE/BUA/27U/0001')


class ConvertApplicantTests(TestCase):
    URL = 'accounts:app_manager_convert_applicant'

    @classmethod
    def setUpTestData(cls):
        from core.models import Applicant, Program, ProgramChoice
        from .models import Faculty
        cls.deg = Faculty.objects.create(name='Faculty of Science', short_name='FOS', programme_type='degree')
        cls.nd_fac = Faculty.objects.create(name='School of Diploma', short_name='SDS', programme_type='nd')
        cls.nce_fac = Faculty.objects.create(name='School of NCE', short_name='SNE', programme_type='nce')
        cls.csc = Department.objects.create(faculty=cls.deg, short_name='CSC', name='Computer Science')
        cls.bed = Department.objects.create(faculty=cls.deg, short_name='BED', name='Biology Education')
        cls.dph = Department.objects.create(faculty=cls.nd_fac, short_name='DPH', name='Diploma Public Health')
        cls.ncis = Department.objects.create(faculty=cls.nce_fac, short_name='NCIS', name='NCE Islamic Studies')
        cls.l100 = Level.objects.get_or_create(name='100', defaults=dict(display_name='100 Level', order=11, programme_type='degree'))[0]
        cls.l200 = Level.objects.get_or_create(name='200', defaults=dict(display_name='200 Level', order=12, programme_type='degree'))[0]
        cls.nd1 = Level.objects.get(name='ND1')
        cls.nce1 = Level.objects.get(name='NCE1')
        cls.session = AcademicSession.objects.create(
            name='2026/2027', start_year=2026, end_year=2027, is_active=True,
            start_date='2026-09-01', end_date='2027-08-31', registration_deadline='2026-10-31')
        cls.reg = User.objects.create_user(username='reg', password='x', user_type='application_manager', is_verified=True)
        cls.prog = Program.objects.create(name='Computer Science', program_type='degree')
        cls.choice = ProgramChoice.objects.create(program_type='degree', name='Computer Science')

    def make_applicant(self, username='amos', status='approved', program=None, mode='utme', choice=None,
                       email=None, department_name='Computer Science', form=True):
        from core.models import Applicant, ScreeningForm, ProgramChoice
        user = User.objects.create_user(username=username, password='Applicant#1', user_type='applicant',
                                        email=email or f'{username}@example.com')
        applicant = Applicant.objects.create(user=user, state='Taraba', phone_number='08011112222',
                                             programs=program or self.prog, mode=mode, status=status)
        if form:
            ptype = (program or self.prog).program_type
            choice = choice or ProgramChoice.objects.get_or_create(program_type=ptype, name=department_name)[0]
            ScreeningForm.objects.create(
                applicant=applicant, first_name='Amos', middle_name='N/A', surname='Timothy',
                date_of_birth='2005-04-03', sex='M', state_of_origin='Taraba', local_government='Jalingo',
                email=user.email, phone_number='08011112222', contact_address='Mile Six, Jalingo',
                jamb_score='250', first_choice=choice)
        return applicant

    def post_data(self, **kw):
        data = dict(first_name='Amos', last_name='Timothy', email='amos@example.com', gender='M',
                    department=self.csc.id, level=self.l100.id, session=self.session.id)
        data.update(kw)
        return data

    def go(self, applicant, data=None):
        self.client.force_login(self.reg)
        url = reverse(self.URL, args=[applicant.id])
        return self.client.post(url, data) if data is not None else self.client.get(url)

    # --- access ---
    def test_only_the_registrar_can_convert(self):
        applicant = self.make_applicant()
        stu = User.objects.create_user(username='stu', password='x', user_type='student')
        staff = User.objects.create_user(username='stf', password='x', user_type='staff')
        eo = User.objects.create_user(username='exo', password='x', user_type='exam_officer')
        for user in (None, stu, staff, eo):
            self.client.logout()
            if user:
                self.client.force_login(user)
            url = reverse(self.URL, args=[applicant.id])
            self.assertNotEqual(self.client.get(url).status_code, 200)
            self.client.post(url, self.post_data())
        applicant.user.refresh_from_db()
        self.assertEqual(applicant.user.user_type, 'applicant')
        self.assertFalse(StudentProfile.objects.filter(user=applicant.user).exists())

    # --- who can be converted ---
    def test_only_admitted_applicants_with_a_form_can_be_made_students(self):
        for status in ('pending_review', 'rejected', 'not_applied'):
            applicant = self.make_applicant(username=f'a_{status}', status=status)
            response = self.go(applicant, self.post_data())
            self.assertRedirects(response, reverse('accounts:app_manager_applicant_detail', args=[applicant.id]))
            applicant.user.refresh_from_db()
            self.assertEqual(applicant.user.user_type, 'applicant')
        noform = self.make_applicant(username='noform', form=False)
        self.go(noform, self.post_data())
        noform.user.refresh_from_db()
        self.assertEqual(noform.user.user_type, 'applicant')

    # --- the form ---
    def test_form_is_prefilled_from_the_screening_form(self):
        response = self.go(self.make_applicant())
        self.assertEqual(response.status_code, 200)
        values = response.context['values']
        self.assertEqual((values['first_name'], values['last_name'], values['gender']), ('Amos', 'Timothy', 'M'))
        self.assertEqual(values['department'], str(self.csc.id))          # matched from their first choice
        self.assertEqual(values['level'], str(self.l100.id))              # first level of the programme
        self.assertEqual(values['session'], str(self.session.id))
        self.assertEqual(response.context['id_preview'], 'LCE/CS/26U/0001')
        self.assertContains(response, 'Create student')

    def test_direct_entry_starts_one_level_up(self):
        values = self.go(self.make_applicant(mode='de')).context['values']
        self.assertEqual(values['level'], str(self.l200.id))

    # --- converting ---
    def test_conversion_creates_the_student_on_the_applicants_own_account(self):
        from dashboard.models import Notification
        applicant = self.make_applicant()
        pk = applicant.user.pk
        self.go(applicant, self.post_data())
        user = User.objects.get(pk=pk)
        self.assertEqual((user.user_type, user.id_number), ('student', 'LCE/CS/26U/0001'))
        self.assertTrue(user.check_password('Applicant#1'))              # keeps the password they chose
        self.assertEqual((user.first_name, user.last_name, user.email), ('Amos', 'Timothy', 'amos@example.com'))
        p = user.studentprofile
        self.assertEqual((p.department, p.faculty, p.current_level, p.current_session),
                         (self.csc, self.deg, self.l100, self.session))
        self.assertEqual((p.programme_type, p.admission_year, p.gender), ('degree', '2026', 'M'))
        self.assertEqual((str(p.date_of_birth), p.state_of_origin, p.local_government, p.permanent_address),
                         ('2005-04-03', 'Taraba', 'Jalingo', 'Mile Six, Jalingo'))
        self.assertTrue(ApplicationActivity.objects.filter(
            applicant=applicant, action='converted_to_student', details__contains='LCE/CS/26U/0001').exists())
        self.assertTrue(Notification.objects.filter(user=user, message__contains='LCE/CS/26U/0001').exists())
        applicant.refresh_from_db()
        self.assertEqual(applicant.status, 'approved')
        from django.contrib.auth import authenticate
        self.assertIsNotNone(authenticate(username='LCE/CS/26U/0001', password='Applicant#1'))   # student login works

    def test_a_second_submit_does_not_make_a_second_student(self):
        applicant = self.make_applicant()
        self.go(applicant, self.post_data())
        self.go(applicant, self.post_data())
        self.assertEqual(StudentProfile.objects.filter(user=applicant.user).count(), 1)
        self.assertEqual(ApplicationActivity.objects.filter(applicant=applicant, action='converted_to_student').count(), 1)
        applicant.user.refresh_from_db()
        self.assertEqual(applicant.user.id_number, 'LCE/CS/26U/0001')

    def test_ids_run_in_order_per_department_and_skip_taken_numbers(self):
        User.objects.create_user(username='old', password='x', user_type='student', id_number='LCE/CS/26U/0005')
        first = self.make_applicant('one')
        second = self.make_applicant('two')
        self.go(first, self.post_data(email='one@x.com'))
        self.go(second, self.post_data(email='two@x.com'))
        other = self.make_applicant('three', department_name='Biology Education')
        self.go(other, self.post_data(email='three@x.com', department=self.bed.id))
        ids = [User.objects.get(pk=a.user.pk).id_number for a in (first, second, other)]
        self.assertEqual(ids, ['LCE/CS/26U/0006', 'LCE/CS/26U/0007', 'LCE/BE/26U/0001'])

    def test_nd_and_nce_use_their_own_formats_and_first_levels(self):
        from core.models import Program
        nd = self.make_applicant('ndp', program=Program.objects.create(name='Public Health', program_type='diploma'),
                                 department_name='Diploma Public Health')
        self.assertEqual(self.go(nd).context['values']['level'], str(self.nd1.id))
        self.go(nd, self.post_data(email='nd@x.com', department=self.dph.id, level=self.nd1.id))
        self.assertEqual(User.objects.get(pk=nd.user.pk).id_number, 'LCE/DIP/PH/26/0001')
        nce = self.make_applicant('ncep', program=Program.objects.create(name='Islamic Studies', program_type='nce'),
                                  department_name='NCE Islamic Studies')
        self.go(nce, self.post_data(email='nce@x.com', department=self.ncis.id, level=self.nce1.id))
        self.assertEqual(User.objects.get(pk=nce.user.pk).id_number, 'LCE/NCE/ISS/26/0001')

    def test_bad_input_saves_nothing(self):
        applicant = self.make_applicant()
        other = User.objects.create_user(username='taken', password='x', user_type='student', email='used@example.com')
        for bad in (dict(gender=''), dict(department=''), dict(first_name=''), dict(email=''),
                    dict(email='USED@example.com'), dict(department=self.dph.id),      # ND dept for a degree applicant
                    dict(level=self.nd1.id), dict(session='999999'), dict(gender='X')):
            self.go(applicant, self.post_data(**bad))
            applicant.user.refresh_from_db()
            self.assertEqual(applicant.user.user_type, 'applicant', bad)
        self.assertFalse(StudentProfile.objects.filter(user=applicant.user).exists())
        # their own current email is fine
        self.go(applicant, self.post_data(email=applicant.user.email))
        self.assertEqual(User.objects.get(pk=applicant.user.pk).user_type, 'student')

    def test_a_clash_with_another_registrar_picks_the_next_number(self):
        from unittest import mock
        User.objects.create_user(username='clash', password='x', user_type='student', id_number='LCE/CS/26U/0001')
        applicant = self.make_applicant()
        with mock.patch('accounts.app_manager_views.next_student_id',
                        side_effect=['LCE/CS/26U/0001', 'LCE/CS/26U/0002', 'LCE/CS/26U/0002']):
            self.go(applicant, self.post_data())
        self.assertEqual(User.objects.get(pk=applicant.user.pk).id_number, 'LCE/CS/26U/0002')

    def test_status_of_someone_already_a_student_cannot_be_changed(self):
        applicant = self.make_applicant()
        self.go(applicant, self.post_data())
        response = self.client.post(reverse('accounts:app_manager_applicant_detail', args=[applicant.id]),
                                    {'action': 'change_status', 'status': 'rejected', 'comment': 'oops'})
        self.assertEqual(response.status_code, 302)
        applicant.refresh_from_db()
        self.assertEqual(applicant.status, 'approved')

    # --- the button ---
    def test_detail_page_button_and_student_id(self):
        ok = self.make_applicant('ok')
        pending = self.make_applicant('pend', status='pending_review')
        self.client.force_login(self.reg)
        self.assertContains(self.client.get(reverse('accounts:app_manager_applicant_detail', args=[ok.id])), 'Make student')
        self.assertNotContains(self.client.get(reverse('accounts:app_manager_applicant_detail', args=[pending.id])), 'Make student')
        self.go(ok, self.post_data())
        page = self.client.get(reverse('accounts:app_manager_applicant_detail', args=[ok.id]))
        self.assertContains(page, 'LCE/CS/26U/0001')
        self.assertNotContains(page, 'Make student')


class HodCreateStudentSwitchTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        from .models import Faculty
        cls.fac = Faculty.objects.create(name='Faculty of Education', short_name='EDU', programme_type='degree')
        cls.dept = Department.objects.create(faculty=cls.fac, short_name='BED', name='Biology Education')
        cls.hod_user = User.objects.create_user(username='hod', password='x', user_type='staff', is_verified=True)
        StaffProfile.objects.update_or_create(user=cls.hod_user, defaults=dict(
            staff_id='H1', staff_type='academic', faculty=cls.fac, department=cls.dept,
            qualification='PhD', is_head_of_department=True))
        cls.eo = User.objects.create_user(username='exo', password='x', user_type='exam_officer', is_verified=True)
        ExamOfficerProfile.objects.update_or_create(user=cls.eo, defaults=dict(staff_id='E1', can_manage_degree=True))

    def test_hod_cannot_create_students_by_default(self):
        self.client.force_login(self.hod_user)
        url = reverse('accounts:create_student')
        self.assertRedirects(self.client.get(url), reverse('dashboard:staff_dashboard'), fetch_redirect_response=False)
        before = User.objects.count()
        self.client.post(url, {'first_name': 'A', 'last_name': 'B', 'id_number': 'LCE/BED/26U/0001'})
        self.assertEqual(User.objects.count(), before)
        for page in (reverse('dashboard:staff_dashboard'), reverse('accounts:manage_courses')):
            self.assertNotContains(self.client.get(page), 'Create Student')

    def test_hod_still_sees_department_students(self):
        self.client.force_login(self.hod_user)
        self.assertEqual(self.client.get(reverse('accounts:department_students')).status_code, 200)

    @override_settings(HOD_CREATE_STUDENT_ENABLED=True)
    def test_switching_it_on_brings_it_back(self):
        self.client.force_login(self.hod_user)
        self.assertEqual(self.client.get(reverse('accounts:create_student')).status_code, 200)
        self.assertContains(self.client.get(reverse('dashboard:staff_dashboard')), 'Create Student')

    def test_exam_officer_can_still_create_students(self):
        self.client.force_login(self.eo)
        self.assertEqual(self.client.get(reverse('accounts:exam_officer_create_student')).status_code, 200)


class StudentNameLockTests(TestCase):
    """A student's name (and other record fields) can only be changed by the exam officer - on screen or by API."""
    API_USER = '/api/accounts/profile/'
    API_STUDENT = '/api/accounts/student-profile/'
    API_STAFF = '/api/accounts/staff-profile/'

    @classmethod
    def setUpTestData(cls):
        from .models import Faculty
        cls.fac = Faculty.objects.create(name='Faculty of Education', short_name='EDU', programme_type='degree')
        cls.dept = Department.objects.create(faculty=cls.fac, short_name='BED', name='Biology Education')
        cls.lvl = Level.objects.get_or_create(name='200', defaults=dict(display_name='200 Level', order=12, programme_type='degree'))[0]
        cls.lvl2 = Level.objects.get_or_create(name='300', defaults=dict(display_name='300 Level', order=13, programme_type='degree'))[0]
        cls.user = User.objects.create_user(username='stu', password='x', user_type='student', first_name='Amina',
                                            last_name='Danjuma', id_number='LCE/BE/25U/0001', email='amina@example.com',
                                            phone_number='08011112222', is_verified=True)
        StudentProfile.objects.update_or_create(user=cls.user, defaults=dict(
            faculty=cls.fac, department=cls.dept, current_level=cls.lvl, programme_type='degree', gender='F',
            admission_year='2025', program='BEd', cgpa=Decimal('2.50'), state_of_origin='Taraba',
            local_government='Jalingo', permanent_address='Jalingo'))
        su = User.objects.create_user(username='lect', password='x', user_type='staff', first_name='Lect', last_name='Urer')
        StaffProfile.objects.update_or_create(user=su, defaults=dict(
            staff_id='L1', staff_type='academic', faculty=cls.fac, department=cls.dept, qualification='MSc',
            is_head_of_department=False))
        cls.staff_user = su

    def setUp(self):
        self.client.force_login(self.user)

    def fresh(self):
        self.user.refresh_from_db()
        return self.user, StudentProfile.objects.get(user=self.user)

    def full_form(self, **kw):
        from django.core.files.uploadedfile import SimpleUploadedFile
        gif = (b'GIF89a\x01\x00\x01\x00\x80\x00\x00\x00\x00\x00\xff\xff\xff!\xf9\x04\x01\x00\x00\x00\x00,'
               b'\x00\x00\x00\x00\x01\x00\x01\x00\x00\x02\x02D\x01\x00;')
        data = dict(email='amina@example.com', phone_number='08011112222', date_of_birth='2005-01-02', gender='F',
                    state_of_origin='Taraba', local_government='Jalingo', permanent_address='Mile Six, Jalingo',
                    profile_picture=SimpleUploadedFile('me.gif', gif, content_type='image/gif'))
        data.update(kw)
        return data

    # ---------- the screen ----------
    def test_screen_shows_the_name_but_cannot_edit_it(self):
        response = self.client.get(reverse('accounts:edit_student_profile'))
        html = response.content.decode()
        self.assertContains(response, 'Amina')
        self.assertContains(response, 'Danjuma')
        self.assertNotIn('name="first_name"', html)
        self.assertNotIn('name="last_name"', html)
        self.assertContains(response, 'exam officer')

    def test_posted_names_are_ignored_and_names_are_not_required(self):
        import tempfile
        with override_settings(MEDIA_ROOT=tempfile.mkdtemp()):
            self.client.post(reverse('accounts:edit_student_profile'),
                             self.full_form(first_name='Hacker', last_name='Changed', phone_number='08099998888'))
        user, profile = self.fresh()
        self.assertEqual((user.first_name, user.last_name), ('Amina', 'Danjuma'))        # name untouched
        self.assertEqual(user.phone_number, '08099998888')                                # the rest still saved
        self.assertEqual(profile.permanent_address, 'Mile Six, Jalingo')

    # ---------- the API cannot be used to get round it ----------
    def patch(self, url, data):
        return self.client.patch(url, data, content_type='application/json')

    def test_api_cannot_change_a_students_name(self):
        for field in ('first_name', 'last_name'):
            self.assertEqual(self.patch(self.API_USER, {field: 'Changed'}).status_code, 400, field)
        user, _ = self.fresh()
        self.assertEqual((user.first_name, user.last_name), ('Amina', 'Danjuma'))

    def test_api_cannot_change_account_type_id_or_username(self):
        for data in ({'user_type': 'bursar'}, {'user_type': 'admin'}, {'is_verified': False},
                     {'id_number': 'LCE/BE/25U/0002'}, {'username': 'someone_else'}):
            self.assertEqual(self.patch(self.API_USER, data).status_code, 400, data)
        user, _ = self.fresh()
        self.assertEqual((user.user_type, user.is_verified, user.id_number, user.username),
                         ('student', True, 'LCE/BE/25U/0001', 'stu'))
        # and a student still cannot reach the bursar pages
        self.assertNotEqual(self.client.get(reverse('accounts:bursar_dashboard')).status_code, 200)

    def test_api_cannot_change_level_cgpa_year_or_program(self):
        self.patch(self.API_STUDENT, {'cgpa': '5.00', 'current_level': self.lvl2.id, 'admission_year': '2020',
                                      'program': 'BSc', 'current_semester': 'second'})
        _, profile = self.fresh()
        self.assertEqual((profile.cgpa, profile.current_level, profile.admission_year, profile.program,
                          profile.current_semester), (Decimal('2.50'), self.lvl, '2025', 'BEd', 'first'))

    def test_api_still_allows_contact_details_and_personal_details(self):
        self.assertEqual(self.patch(self.API_USER, {'email': 'new@example.com', 'phone_number': '08033334444'}).status_code, 200)
        self.assertEqual(self.patch(self.API_STUDENT, {'permanent_address': 'New address', 'gender': 'F'}).status_code, 200)
        user, profile = self.fresh()
        self.assertEqual((user.email, user.phone_number, profile.permanent_address),
                         ('new@example.com', '08033334444', 'New address'))

    def test_sending_the_unchanged_name_back_is_fine(self):
        self.assertEqual(self.patch(self.API_USER, {'first_name': 'Amina', 'last_name': 'Danjuma',
                                                    'email': 'amina2@example.com'}).status_code, 200)

    def test_api_cannot_make_a_staff_member_head_of_department(self):
        self.client.force_login(self.staff_user)
        self.patch(self.API_STAFF, {'is_head_of_department': True, 'staff_type': 'non_academic', 'staff_id': 'X9'})
        staff = StaffProfile.objects.get(user=self.staff_user)
        self.assertEqual((staff.is_head_of_department, staff.staff_type, staff.staff_id), (False, 'academic', 'L1'))
        self.assertEqual(self.patch(self.API_USER, {'user_type': 'admin'}).status_code, 400)
        self.assertEqual(User.objects.get(pk=self.staff_user.pk).user_type, 'staff')

    def test_exam_officer_can_still_change_a_name(self):
        officer = User.objects.create_user(username='exo', password='x', user_type='exam_officer', is_verified=True)
        ExamOfficerProfile.objects.update_or_create(user=officer, defaults=dict(staff_id='E1', can_manage_degree=True))
        self.client.force_login(officer)
        student = StudentProfile.objects.get(user=self.user)
        session = AcademicSession.objects.create(name='2026/2027', start_year=2026, end_year=2027, is_active=True,
                                                 start_date='2026-09-01', end_date='2027-08-31',
                                                 registration_deadline='2026-10-31')
        response = self.client.post(reverse('accounts:exam_officer_edit_student', args=[student.id]), dict(
            first_name='Amina', last_name='Danjuma-Bello', email='amina@example.com', id_number='LCE/BE/25U/0001',
            gender='F', department=self.dept.id, level=self.lvl.id, admission_year='2025', session=session.id))
        self.user.refresh_from_db()
        self.assertEqual(self.user.last_name, 'Danjuma-Bello')


class ImportNdNceTests(TestCase):
    """ND and NCE students come in through the same import; finished students stay in the session they finished."""
    HEADER = ImportStudentFormTests.HEADER

    @classmethod
    def setUpTestData(cls):
        from .models import Faculty
        nd = Faculty.objects.create(name='School of Diploma', short_name='SDS', programme_type='nd')
        nce = Faculty.objects.create(name='School of NCE', short_name='SNE', programme_type='nce')
        deg = Faculty.objects.create(name='Faculty of Arts', short_name='FOA', programme_type='degree')
        cls.dph = Department.objects.create(faculty=nd, short_name='DPH', name='Diploma Public Health')
        cls.ncbe = Department.objects.create(faculty=nce, short_name='NCBE', name='NCE Business Education')
        cls.irs = Department.objects.create(faculty=deg, short_name='IRS', name='Islamic Religious Studies')
        cls.past = AcademicSession.objects.create(name='2025/2026', start_year=2025, end_year=2026,
                                                  start_date='2025-09-01', end_date='2026-08-31',
                                                  registration_deadline='2025-10-31')
        cls.now = AcademicSession.objects.create(name='2026/2027', start_year=2026, end_year=2027, is_active=True,
                                                 start_date='2026-09-01', end_date='2027-08-31',
                                                 registration_deadline='2026-10-31')
        cls.nd2 = Level.objects.get(name='ND2')
        cls.nd1 = Level.objects.get(name='ND1')
        cls.nce2 = Level.objects.get(name='NCE2')
        cls.l200 = Level.objects.get_or_create(name='200', defaults=dict(display_name='200 Level', order=12, programme_type='degree'))[0]
        cls.l100 = Level.objects.get_or_create(name='100', defaults=dict(display_name='100 Level', order=11, programme_type='degree'))[0]

    def nd_row(self, name, email, level='ND 2', enrolled='2024/2025', sid='APK/PHT/25/002'):
        return (f'12/9/2026 10:00:00,{name},{sid},Female,{email},Jalingo,08011112222,ND,,,,,,,,,,'
                f'Diploma Public Health,{level},{enrolled}')

    def nce_row(self, name, email, level='NCE 2', enrolled='2024/2025', sid='APK/BED/2024/005'):
        return (f'12/9/2026 10:00:00,{name},{sid},Male,{email},Jalingo,08011112222,NCE,,,,,,,,NCE Business Education,'
                f'{level},,,{enrolled}')

    def run_import(self, rows, commit=False):
        return ImportStudentFormTests._run(self, rows, commit)

    def test_finished_nd_and_nce_students_are_added_in_the_session_they_finished(self):
        rep, _ = self.run_import([self.nd_row('Amina Abubakar', 'a@yopmail.com'),
                                  self.nd_row('Hajara Musa', 'h@x.com', sid='APK/PHT/25/019'),
                                  self.nce_row('Zakari Lawan', 'z@x.com')], commit=True)
        self.assertEqual(sorted(r['action'] for r in rep), ['NEW', 'NEW', 'NEW'])
        a = User.objects.get(first_name='Amina')
        p = a.studentprofile
        self.assertEqual((p.current_level, p.current_session, p.admission_year, p.programme_type, p.department),
                         (self.nd2, self.past, '2024', 'nd', self.dph))      # finished 2025/2026, not moved to now
        ids = sorted(User.objects.filter(user_type='student', studentprofile__programme_type='nd').values_list('id_number', flat=True))
        self.assertEqual(ids, ['LCE/DIP/PH/24/0001', 'LCE/DIP/PH/24/0002'])    # next free numbers, no clash in one run
        z = User.objects.get(first_name='Zakari').studentprofile
        self.assertEqual((z.current_level, z.current_session, User.objects.get(first_name='Zakari').id_number),
                         (self.nce2, self.past, 'LCE/NCE/BED/24/0001'))
        self.assertTrue(any('temporary email' in r['detail'] for r in rep))

    def test_current_cohort_nd_student_goes_into_the_active_session(self):
        self.run_import([self.nd_row('Ruth Peter', 'r@x.com', level='ND 2', enrolled='2025/2026')], commit=True)
        p = User.objects.get(first_name='Ruth').studentprofile
        self.assertEqual((p.current_level, p.current_session, p.admission_year), (self.nd2, self.now, '2025'))
        self.assertEqual(User.objects.get(first_name='Ruth').id_number, 'LCE/DIP/PH/25/0001')

    def test_numbers_continue_after_existing_students_and_rerun_adds_nobody(self):
        User.objects.create_user(username='old', password='x', user_type='student', id_number='LCE/DIP/PH/24/0020')
        rows = [self.nd_row('Amina Abubakar', 'a@x.com')]
        self.run_import(rows, commit=True)
        self.assertEqual(User.objects.get(first_name='Amina').id_number, 'LCE/DIP/PH/24/0021')
        rep, _ = self.run_import(rows, commit=True)
        self.assertEqual(rep[0]['action'], 'EXISTS')
        self.assertEqual(User.objects.filter(first_name='Amina').count(), 1)

    def test_an_id_from_another_scheme_is_not_mistaken_for_an_lce_number(self):
        other = User.objects.create_user(username='josline', password='x', user_type='student', first_name='Josline',
                                         last_name='Sunkani', id_number='LCE/DIP/PH/24/0002')
        StudentProfile.objects.update_or_create(user=other, defaults=dict(
            faculty=self.dph.faculty, department=self.dph, current_level=self.nd2, programme_type='nd',
            current_session=self.past, admission_year='2024', gender='F', state_of_origin='', local_government=''))
        rep, _ = self.run_import([self.nd_row('Abdulrasheed Aliyu', 'ab@x.com', sid='APK/PHT/24/002')], commit=True)
        self.assertEqual(rep[0]['action'], 'NEW')
        self.assertEqual(User.objects.get(first_name='Abdulrasheed').id_number, 'LCE/DIP/PH/24/0003')

    def test_same_person_twice_in_one_batch_is_held_back(self):
        rep, _ = self.run_import([self.nd_row('Rayyan Ibrahim', 'r1@yopmail.com'),
                                  self.nd_row('Rayyan Ibrahim', 'r2@gmail.com')], commit=True)
        self.assertEqual([r['action'] for r in rep], ['FLAG', 'FLAG'])
        self.assertFalse(User.objects.filter(first_name='Rayyan').exists())

    def test_finished_student_with_no_such_session_is_flagged_not_misplaced(self):
        AcademicSession.objects.filter(name='2025/2026').delete()
        rep, _ = self.run_import([self.nd_row('Amina Abubakar', 'a@x.com')], commit=True)
        self.assertEqual(rep[0]['action'], 'FLAG')
        self.assertFalse(User.objects.filter(first_name='Amina').exists())

    def test_islamic_religious_studies_is_recognised(self):
        row = (f'12/9/2026 10:00:00,Murjanat Ahmad,LCE/IS/25U/0006,Female,m@x.com,Jalingo,08011112222,Degree,'
               f'Faculty of Arts,,,Islamic Religious Studies,,,200 Level,,,,,2025/2026')
        rep, _ = self.run_import([row], commit=True)
        self.assertEqual(rep[0]['action'], 'NEW')
        self.assertEqual(User.objects.get(first_name='Murjanat').id_number, 'LCE/IS/25U/0006')


class RegistrarOverviewTests(TestCase):
    """Registrar: sees every payment, student and staff member, and can create staff - nothing else."""
    @classmethod
    def setUpTestData(cls):
        from core.models import Applicant, Program, ScreeningPayment
        from .models import Faculty
        cls.fac = Faculty.objects.create(name='Faculty of Education', short_name='EDU', programme_type='degree')
        cls.dept = Department.objects.create(faculty=cls.fac, short_name='BED', name='Biology Education')
        cls.dept2 = Department.objects.create(faculty=cls.fac, short_name='HED', name='Health Education')
        cls.lvl = Level.objects.get_or_create(name='200', defaults=dict(display_name='200 Level', order=12, programme_type='degree'))[0]
        cls.sess = AcademicSession.objects.create(name='2026/2027', start_year=2026, end_year=2027, is_active=True,
                                                  start_date='2026-09-01', end_date='2027-08-31',
                                                  registration_deadline='2026-10-31')
        cls.reg = User.objects.create_user(username='reg', password='x', user_type='application_manager', is_verified=True)
        cls.bursar = User.objects.create_user(username='bur', password='x', user_type='bursar', is_verified=True)
        cls.stu_user = User.objects.create_user(username='s1', password='x', user_type='student', first_name='Amina',
                                                last_name='Danjuma', id_number='LCE/BE/25U/0001', email='a@x.com')
        cls.student = StudentProfile.objects.update_or_create(user=cls.stu_user, defaults=dict(
            faculty=cls.fac, department=cls.dept, current_level=cls.lvl, current_session=cls.sess,
            programme_type='degree', gender='F', admission_year='2025', state_of_origin='', local_government=''))[0]
        PaymentTransaction.objects.create(student=cls.student, payment_type='school_fees', amount=Decimal('60000'),
                                          reference='SF-1', status='success', session='2026/2027', semester='first')
        PaymentTransaction.objects.create(student=cls.student, payment_type='other', amount=Decimal('7500'),
                                          reference='OF-1', status='success', session='2026/2027', semester='first',
                                          description='Ego Exam Fee')
        PaymentTransaction.objects.create(student=cls.student, payment_type='school_fees', amount=Decimal('999'),
                                          reference='SF-2', status='failed', session='2026/2027', semester='first')
        au = User.objects.create_user(username='ap', password='x', user_type='applicant', first_name='Ola', last_name='Applicant')
        applicant = Applicant.objects.create(user=au, state='Taraba', phone_number='0801', mode='utme',
                                             programs=Program.objects.create(name='Biology Education', program_type='degree'))
        ScreeningPayment.objects.create(applicant=applicant, amount=Decimal('12000'), reference='SC-1', status='success')
        for i, (uname, dept, head) in enumerate((('h1', cls.dept, True), ('t1', cls.dept, False))):
            su = User.objects.create_user(username=uname, password='x', user_type='staff', first_name=f'Staff{i}', last_name='Member', email=f'{uname}@x.com')
            StaffProfile.objects.update_or_create(user=su, defaults=dict(
                staff_id=f'LCE/STF/000{i + 1}', staff_type='academic', faculty=cls.fac, department=dept,
                qualification='MSc', is_head_of_department=head))
        StaffSalary.objects.create(staff=StaffProfile.objects.get(user__username='t1'), monthly_amount=Decimal('123456'))
        cls.urls = [reverse(n) for n in ('accounts:registrar_payments', 'accounts:registrar_students',
                                          'accounts:registrar_staff', 'accounts:registrar_create_staff')]

    def setUp(self):
        self.client.force_login(self.reg)

    # ---- access
    def test_only_the_registrar_gets_in(self):
        for user in (None, self.stu_user, self.bursar, User.objects.get(username='t1')):
            self.client.logout()
            if user:
                self.client.force_login(user)
            for url in self.urls + [reverse('accounts:registrar_payments') + '?kind=application']:
                self.assertNotEqual(self.client.get(url).status_code, 200, (user, url))
            before = User.objects.count()
            self.client.post(reverse('accounts:registrar_create_staff'), {'first_name': 'A', 'last_name': 'B',
                             'email': 'new@x.com', 'staff_type': 'academic', 'department': self.dept.id})
            self.assertEqual(User.objects.count(), before)

    # ---- payments
    def test_payments_show_all_kinds_and_totals_count_successful_only(self):
        r = self.client.get(reverse('accounts:registrar_payments'))
        self.assertContains(r, 'Ego Exam Fee')
        self.assertContains(r, 'SF-1')
        self.assertEqual((r.context['total_school'], r.context['total_other'], r.context['total_application']),
                         (Decimal('60000.00'), Decimal('7500.00'), Decimal('12000.00')))
        app = self.client.get(reverse('accounts:registrar_payments'), {'kind': 'application'})
        self.assertContains(app, 'SC-1')
        self.assertContains(app, 'Ola Applicant')
        filtered = self.client.get(reverse('accounts:registrar_payments'), {'status': 'failed'})
        self.assertEqual(filtered.context['filtered_total'], 0)
        self.assertEqual(filtered.context['page_obj'].paginator.count, 1)
        self.assertEqual(self.client.get(reverse('accounts:registrar_payments'), {'q': 'Danjuma', 'type': 'other'}).context['page_obj'].paginator.count, 1)

    def test_payment_pages_cannot_change_anything(self):
        before = PaymentTransaction.objects.count()
        self.client.post(reverse('accounts:registrar_payments'), {'status': 'success'})
        self.assertEqual(PaymentTransaction.objects.count(), before)
        self.assertEqual(PaymentTransaction.objects.get(reference='SF-2').status, 'failed')

    # ---- students and staff
    def test_students_list_filters(self):
        url = reverse('accounts:registrar_students')
        self.assertContains(self.client.get(url), 'LCE/BE/25U/0001')
        self.assertContains(self.client.get(url, {'department': self.dept.id, 'q': 'amina'}), 'Amina')
        self.assertNotContains(self.client.get(url, {'department': self.dept2.id}), 'LCE/BE/25U/0001')

    def test_staff_list_shows_heads_and_never_any_salary(self):
        r = self.client.get(reverse('accounts:registrar_staff'))
        self.assertContains(r, 'Staff0 Member')
        self.assertContains(r, 'Head of Department')
        heads = {d['department'].name: d['head'] for d in r.context['departments']}
        self.assertEqual(heads['Biology Education'].user.username, 'h1')
        self.assertIsNone(heads['Health Education'])
        for url in self.urls:
            page = self.client.get(url).content.decode()
            self.assertNotIn('123456', page)
            self.assertNotIn('123,456', page)
            self.assertNotIn('salary', page.lower())

    # ---- creating staff
    def create(self, **kw):
        data = dict(first_name='Lami', last_name='Okafor', email='lami@example.com', phone_number='08011112222',
                    staff_type='academic', department=self.dept2.id, qualification='MSc', date_employed='2026-09-01')
        data.update(kw)
        return self.client.post(reverse('accounts:registrar_create_staff'), data)

    def test_creating_staff_makes_a_working_account_and_shows_the_password_once(self):
        r = self.create(is_head_of_department='on')
        self.assertEqual(r.status_code, 200)
        user = User.objects.get(email='lami@example.com')
        profile = StaffProfile.objects.get(user=user)
        self.assertEqual((user.user_type, user.is_verified, profile.department, profile.faculty, profile.staff_type,
                          profile.is_head_of_department, str(profile.date_employed)),
                         ('staff', True, self.dept2, self.fac, 'academic', True, '2026-09-01'))
        self.assertTrue(profile.staff_id.startswith('LCE/STF/'))
        self.assertEqual(user.username, profile.staff_id.replace('/', '_').lower())
        password = r.context['password']
        self.assertEqual(len(password), 10)
        self.assertContains(r, password)
        self.assertIn('no-store', r['Cache-Control'].lower())
        self.assertNotIn(password, ''.join(str(m) for m in r.context['messages']))
        # the staff member can really sign in, by username or by email
        from django.contrib.auth import authenticate
        from .utils import resolve_login_username
        self.assertIsNotNone(authenticate(username=user.username, password=password))
        self.assertIsNotNone(authenticate(username=resolve_login_username('lami@example.com'), password=password))
        # the password is not recoverable from the list pages
        self.assertNotContains(self.client.get(reverse('accounts:registrar_staff')), password)
        # and the new head now shows for the department
        heads = {d['department'].name: d['head'] for d in self.client.get(reverse('accounts:registrar_staff')).context['departments']}
        self.assertEqual(heads['Health Education'], profile)

    def test_staff_ids_follow_on_and_passwords_are_different(self):
        self.create(email='a@example.com')
        self.create(email='b@example.com')
        ids = sorted(StaffProfile.objects.filter(user__email__in=['a@example.com', 'b@example.com']).values_list('staff_id', flat=True))
        self.assertEqual(ids, ['LCE/STF/0003', 'LCE/STF/0004'])      # after the two seeded staff

    def test_bad_input_creates_nothing(self):
        before = (User.objects.count(), StaffProfile.objects.count())
        for bad in (dict(first_name=''), dict(last_name=''), dict(email=''), dict(email='T1@X.com'),   # email already used
                    dict(staff_type='boss'), dict(staff_type=''), dict(department=''), dict(department='999999'),
                    dict(date_employed='not-a-date')):
            self.assertEqual(self.create(**bad).status_code, 200, bad)
        self.assertEqual((User.objects.count(), StaffProfile.objects.count()), before)

    def test_a_department_can_have_only_one_head(self):
        self.create(email='first@example.com', is_head_of_department='on')
        r = self.create(email='second@example.com', is_head_of_department='on')
        self.assertFalse(User.objects.filter(email='second@example.com').exists())
        self.assertEqual(StaffProfile.objects.filter(department=self.dept2, is_head_of_department=True).count(), 1)
        self.create(email='third@example.com')          # a non-head is fine
        self.assertTrue(User.objects.filter(email='third@example.com').exists())


class RegistrarAppointHeadTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        from .models import Faculty
        cls.fac = Faculty.objects.create(name='Faculty of Education', short_name='EDU', programme_type='degree')
        cls.bed = Department.objects.create(faculty=cls.fac, short_name='BED', name='Biology Education')
        cls.hed = Department.objects.create(faculty=cls.fac, short_name='HED', name='Health Education')
        cls.reg = User.objects.create_user(username='reg', password='x', user_type='application_manager', is_verified=True)
        cls.url = reverse('accounts:registrar_set_head')

    def staff(self, username, dept, head=False, active=True):
        u = User.objects.create_user(username=username, password='x', user_type='staff', first_name=username.title(),
                                     last_name='Staff', is_active=active)
        StaffProfile.objects.update_or_create(user=u, defaults=dict(
            staff_id=f'LCE/STF/{username}', staff_type='academic', faculty=self.fac, department=dept,
            qualification='MSc', is_head_of_department=head))
        return StaffProfile.objects.get(user=u)

    def setUp(self):
        self.client.force_login(self.reg)

    def heads(self, dept):
        return list(StaffProfile.objects.filter(department=dept, is_head_of_department=True))

    def test_appointing_a_head_replaces_the_old_one(self):
        old, new, other_dept = self.staff('old', self.bed, head=True), self.staff('new', self.bed), self.staff('elsewhere', self.hed, head=True)
        self.client.post(self.url, {'staff_id': new.id, 'action': 'appoint'})
        self.assertEqual(self.heads(self.bed), [new])               # exactly one head
        self.assertEqual(self.heads(self.hed), [other_dept])        # other departments untouched

    def test_appointing_the_current_head_changes_nothing_and_removing_works(self):
        head = self.staff('head', self.bed, head=True)
        self.client.post(self.url, {'staff_id': head.id, 'action': 'appoint'})
        self.assertEqual(self.heads(self.bed), [head])
        self.client.post(self.url, {'staff_id': head.id, 'action': 'remove'})
        self.assertEqual(self.heads(self.bed), [])
        self.client.post(self.url, {'staff_id': head.id, 'action': 'remove'})      # already not a head: harmless
        self.assertEqual(self.heads(self.bed), [])

    def test_appointed_head_gains_the_head_powers_and_removed_one_loses_them(self):
        person = self.staff('person', self.bed)
        self.client.post(self.url, {'staff_id': person.id, 'action': 'appoint'})
        self.client.force_login(person.user)
        self.assertEqual(self.client.get(reverse('accounts:create_course')).status_code, 200)
        self.client.force_login(self.reg)
        self.client.post(self.url, {'staff_id': person.id, 'action': 'remove'})
        self.client.force_login(person.user)
        self.assertEqual(self.client.get(reverse('accounts:create_course')).status_code, 302)

    def test_only_the_registrar_and_only_by_post(self):
        a, b = self.staff('a', self.bed, head=True), self.staff('b', self.bed)
        self.assertEqual(self.client.get(self.url, {'staff_id': b.id, 'action': 'appoint'}).status_code, 405)
        stu = User.objects.create_user(username='stu', password='x', user_type='student')
        for user in (None, stu, a.user, User.objects.create_user(username='bur', password='x', user_type='bursar')):
            self.client.logout()
            if user:
                self.client.force_login(user)
            self.client.post(self.url, {'staff_id': b.id, 'action': 'appoint'})
        self.assertEqual(self.heads(self.bed), [a])

    def test_bad_input_changes_nothing(self):
        head, gone = self.staff('head', self.bed, head=True), self.staff('gone', self.bed, active=False)
        for data in ({'staff_id': '999999', 'action': 'appoint'}, {'staff_id': 'x', 'action': 'appoint'},
                     {'staff_id': gone.id, 'action': 'appoint'}, {'staff_id': head.id, 'action': 'delete'},
                     {'action': 'appoint'}):
            self.client.post(self.url, data)
        self.assertEqual(self.heads(self.bed), [head])

    def test_staff_page_has_the_buttons(self):
        self.staff('head', self.bed, head=True)
        self.staff('plain', self.bed)
        page = self.client.get(reverse('accounts:registrar_staff'))
        self.assertContains(page, 'Make head')
        self.assertContains(page, 'Remove as head')


class RegistrarResultsTests(TestCase):
    """The registrar sees the results sheet (grades, pass/fail, remark) for any department - never scores, never edits."""
    make_student = classmethod(StudentResultsTests.make_student.__func__)
    add_result = StudentResultsTests.add_result
    seed_three_semesters = StudentResultsTests.seed_three_semesters

    @classmethod
    def setUpTestData(cls):
        StudentResultsTests.setUpTestData.__func__(cls)
        cls.reg = User.objects.create_user(username='reg', password='x', user_type='application_manager', is_verified=True)
        cls.url = reverse('accounts:registrar_results')

    def setUp(self):
        self.client.force_login(self.reg)

    def sheet(self, session, level, **extra):
        return self.client.get(self.url, {'session': session.id, 'department': self.dept.id, 'level': level.id, **extra})

    def test_shows_grades_and_remark_for_any_department(self):
        self.seed_three_semesters()
        r = self.sheet(self.s2, self.nce2)
        row = r.context['rows'][0]
        self.assertEqual((row['passed'], row['failed'], row['remark']), ('BED211(A)', 'BED212(F)', 'Carry over'))
        self.assertContains(r, 'BED212(F)')
        past = self.sheet(self.s1, self.nce1)                       # a past session still finds the promoted student
        self.assertEqual(past.context['rows'][0]['remark'], 'Pass')
        self.assertEqual(self.sheet(self.s1, self.nce1, semester='second').context['rows'][0]['passed'],
                         'BED121(A), EDU121(B), GSE121(D)')

    def test_scores_are_never_shown(self):
        self.seed_three_semesters()
        import re
        html = self.sheet(self.s2, self.nce2).content.decode()
        text = re.sub(r'<(script|style).*?</\1>', ' ', html, flags=re.S)
        text = re.sub(r'<[^>]+>', ' ', text)
        for score in ('28', '62', '90', '10', '25', '35'):                  # the test, exam and total scores seeded
            self.assertIsNone(re.search(rf'\b{score}(\.0)?\b', text), score)
        self.assertNotIn('Test score', html)

    def test_view_only_and_registrar_only(self):
        self.seed_three_semesters()
        before = Result.objects.count()
        self.client.post(self.url, {'department': self.dept.id, 'level': self.nce2.id})
        self.assertEqual(Result.objects.count(), before)
        stu = User.objects.create_user(username='stu', password='x', user_type='student')
        for user in (None, stu, User.objects.create_user(username='bur', password='x', user_type='bursar')):
            self.client.logout()
            if user:
                self.client.force_login(user)
            self.assertNotEqual(self.client.get(self.url).status_code, 200)

    def test_bad_filters_do_not_crash(self):
        for params in ({}, {'department': 'x', 'level': 'y', 'session': 'z'}, {'department': '99999', 'level': '99999'},
                       {'department': self.dept.id, 'level': Level.objects.get(name='ND1').id}):   # level of another programme
            self.assertEqual(self.client.get(self.url, params).status_code, 200, params)

    def test_print_layout_has_the_school_header_and_motto(self):
        self.seed_three_semesters()
        page = self.sheet(self.s2, self.nce2)
        self.assertContains(page, 'RESULTS SHEET')
        self.assertContains(page, 'Excellence and Service')

    def test_exam_officer_results_sheet_still_gives_the_same_rows(self):
        self.seed_three_semesters()
        officer = User.objects.create_user(username='exo', password='x', user_type='exam_officer', is_verified=True)
        ExamOfficerProfile.objects.update_or_create(user=officer, defaults=dict(staff_id='E1', can_manage_nce=True))
        self.client.force_login(officer)
        r = self.client.get(reverse('accounts:exam_officer_results_sheet'),
                            {'session': self.s2.id, 'department': self.dept.id, 'level': self.nce2.id})
        self.assertEqual(r.context['student_results'][0]['remark'], 'Carry over')


class RegistrarGpaTests(TestCase):
    make_student = classmethod(StudentResultsTests.make_student.__func__)
    add_result = StudentResultsTests.add_result
    seed_three_semesters = StudentResultsTests.seed_three_semesters

    @classmethod
    def setUpTestData(cls):
        StudentResultsTests.setUpTestData.__func__(cls)
        cls.reg = User.objects.create_user(username='reg', password='x', user_type='application_manager', is_verified=True)
        cls.url = reverse('accounts:registrar_gpa')

    def setUp(self):
        self.client.force_login(self.reg)

    def seeded(self):
        self.seed_three_semesters()
        for course in Course.objects.all():
            recalculate_gpas(course, course.academic_session)

    def test_shows_gpa_cgpa_class_and_remark(self):
        self.seeded()
        r = self.client.get(self.url, {'session': self.s2.id})
        row = r.context['rows'][0]
        self.assertEqual(row['remark'], 'Carry over')                       # BED212 failed in 2025/2026
        self.assertEqual(str(row['cgpa']), str(SemesterGPA.objects.get(student=self.student, academic_session=self.s2).cgpa))
        self.assertContains(r, 'Carry over')
        self.assertContains(r, row['latest_record'].get_classification())
        past = self.client.get(self.url, {'session': self.s1.id}).context['rows'][0]
        self.assertEqual((past['remark'], past['first_semester'] is not None, past['second_semester'] is not None),
                         ('Pass', True, True))

    def test_filters_and_any_department(self):
        self.seeded()
        ok = self.client.get(self.url, {'session': self.s2.id, 'department': self.dept.id, 'level': self.nce2.id})
        self.assertEqual(len(ok.context['rows']), 1)
        other = Department.objects.create(faculty=self.faculty, short_name='XXX', name='Other Dept')
        self.assertEqual(len(self.client.get(self.url, {'session': self.s2.id, 'department': other.id}).context['rows']), 0)
        self.assertEqual(len(self.client.get(self.url, {'session': self.s2.id, 'level': self.nce1.id}).context['rows']), 0)

    def test_view_only_and_registrar_only_and_never_course_scores(self):
        self.seeded()
        before = SemesterGPA.objects.count()
        self.client.post(self.url, {'session': self.s2.id})
        self.assertEqual(SemesterGPA.objects.count(), before)
        import re
        text = re.sub(r'<[^>]+>', ' ', re.sub(r'<(script|style).*?</\1>', ' ', self.client.get(self.url, {'session': self.s2.id}).content.decode(), flags=re.S))
        for score in ('62', '90', '25', '35'):
            self.assertIsNone(re.search(rf'\b{score}(\.0)?\b', text), score)
        stu = User.objects.create_user(username='stu', password='x', user_type='student')
        for user in (None, stu, User.objects.create_user(username='bur', password='x', user_type='bursar')):
            self.client.logout()
            if user:
                self.client.force_login(user)
            self.assertNotEqual(self.client.get(self.url).status_code, 200)

    def test_bad_filters_and_print_header(self):
        self.seeded()
        for params in ({}, {'session': 'x', 'department': 'y', 'level': 'z'}, {'session': '99999'}):
            self.assertEqual(self.client.get(self.url, params).status_code, 200, params)
        page = self.client.get(self.url, {'session': self.s2.id})
        self.assertContains(page, 'ACADEMIC PERFORMANCE REPORT')
        self.assertContains(page, 'Excellence and Service')

    def test_exam_officer_gpa_page_unchanged(self):
        self.seeded()
        officer = User.objects.create_user(username='exo', password='x', user_type='exam_officer', is_verified=True)
        ExamOfficerProfile.objects.update_or_create(user=officer, defaults=dict(staff_id='E1', can_manage_nce=True))
        self.client.force_login(officer)
        r = self.client.get(reverse('accounts:exam_officer_student_gpas'), {'session': self.s2.id, 'level': self.nce2.id})
        self.assertEqual(r.context['student_gpas'][self.student.id]['remark'], 'Carry over')


class ChangePasswordPerPortalTests(TestCase):
    """Every portal can change its own password, inside its own layout,
    and goes back to its own dashboard afterwards."""

    PORTALS = {
        'student': '/dashboard/student-dashboard/',
        'staff': '/dashboard/staff-dashboard/',
        'exam_officer': '/accounts/exam-officer/dashboard/',
        'bursar': '/accounts/bursar/dashboard/',
        'application_manager': '/accounts/app-manager/dashboard/',
    }
    OLD = 'OldPassw0rd!x'
    NEW = 'Brand-New-Pass-7391'

    def make(self, user_type):
        return User.objects.create_user(
            username=f'cp_{user_type}', password=self.OLD, user_type=user_type,
            is_verified=True, first_name='Test', last_name='User')

    def post(self, **over):
        data = {'old_password': self.OLD, 'new_password': self.NEW, 'confirm_password': self.NEW}
        data.update(over)
        return self.client.post(reverse('accounts:change_password'), data)

    def test_requires_login(self):
        r = self.client.get(reverse('accounts:change_password'))
        self.assertEqual(r.status_code, 302)
        self.assertIn('login', r['Location'])

    def test_page_opens_for_every_portal(self):
        for user_type in self.PORTALS:
            self.client.force_login(self.make(user_type))
            r = self.client.get(reverse('accounts:change_password'))
            self.assertEqual(r.status_code, 200, user_type)
            self.assertContains(r, 'name="old_password"', msg_prefix=user_type)
            self.client.logout()

    def test_page_uses_the_users_own_sidebar(self):
        self.client.force_login(self.make('bursar'))
        self.assertContains(self.client.get(reverse('accounts:change_password')), 'Staff Salaries')
        self.client.force_login(self.make('application_manager'))
        r = self.client.get(reverse('accounts:change_password'))
        self.assertContains(r, 'GPA / CGPA')
        self.assertNotContains(r, 'Staff Salaries')

    def test_success_goes_to_own_dashboard_and_stays_logged_in(self):
        for user_type, dash in self.PORTALS.items():
            user = self.make(user_type)
            self.client.force_login(user)
            r = self.post()
            self.assertEqual(r.status_code, 302, user_type)
            self.assertEqual(r['Location'], dash, user_type)
            self.assertEqual(self.client.get(reverse('accounts:change_password')).status_code, 200, user_type)
            user.refresh_from_db()
            self.assertTrue(user.check_password(self.NEW), user_type)
            self.assertFalse(user.check_password(self.OLD), user_type)
            self.client.logout()

    def test_wrong_old_password_changes_nothing(self):
        user = self.make('bursar')
        self.client.force_login(user)
        r = self.post(old_password='not-my-password')
        self.assertRedirects(r, reverse('accounts:change_password'), fetch_redirect_response=False)
        user.refresh_from_db()
        self.assertTrue(user.check_password(self.OLD))

    def test_mismatch_changes_nothing(self):
        user = self.make('application_manager')
        self.client.force_login(user)
        self.post(confirm_password='something-else-123')
        user.refresh_from_db()
        self.assertTrue(user.check_password(self.OLD))

    def test_weak_passwords_rejected(self):
        user = self.make('bursar')
        self.client.force_login(user)
        for weak in ('12345678', 'short1', 'password'):
            self.post(new_password=weak, confirm_password=weak)
            user.refresh_from_db()
            self.assertTrue(user.check_password(self.OLD), weak)

    def test_empty_fields_do_not_crash(self):
        user = self.make('bursar')
        self.client.force_login(user)
        r = self.client.post(reverse('accounts:change_password'), {})
        self.assertEqual(r.status_code, 302)
        user.refresh_from_db()
        self.assertTrue(user.check_password(self.OLD))

    def test_only_changes_own_password(self):
        me, other = self.make('bursar'), self.make('application_manager')
        self.client.force_login(me)
        self.post()
        other.refresh_from_db()
        self.assertTrue(other.check_password(self.OLD))

    def test_sidebar_links_for_bursar_and_registrar(self):
        url = reverse('accounts:change_password')
        for user_type, page in (('bursar', 'accounts:bursar_dashboard'),
                                ('application_manager', 'accounts:app_manager_dashboard')):
            self.client.force_login(self.make(user_type))
            self.assertContains(self.client.get(reverse(page)), f'href="{url}"', msg_prefix=user_type)
            self.client.logout()


class PasswordEyeTests(TestCase):
    """Every page with a password box carries the show/hide (eye) script."""
    LOGIN_PAGES = ['/login/', '/staff/', '/exam/', '/bursar/', '/registrar/', '/manager/', '/applicant/', '/apply/']

    def test_every_login_page_has_a_password_box_and_the_eye_script(self):
        for path in self.LOGIN_PAGES:
            r = self.client.get(path)
            self.assertEqual(r.status_code, 200, path)
            html = r.content.decode()
            self.assertIn('type="password"', html, path)
            self.assertIn('data-password-eye-button', html, path)

    def test_eye_never_submits_the_form_and_hides_again_on_submit(self):
        html = self.client.get('/login/').content.decode()
        self.assertIn("btn.type = 'button'", html)
        self.assertIn("input.type = 'password'", html)

    def test_change_password_and_reset_pages_have_it_too(self):
        user = User.objects.create_user(username='eye_u', password='Pass-12345-xy', user_type='bursar', is_verified=True)
        self.client.force_login(user)
        html = self.client.get(reverse('accounts:change_password')).content.decode()
        self.assertIn('data-password-eye-button', html)


class CoursesDoNotNeedASessionTests(TestCase):
    """A course is not tied to a session: students see it whatever tag it carries,
    and a new course is created without one."""

    @classmethod
    def setUpTestData(cls):
        cls.faculty = Faculty.objects.create(name='School of NCE', short_name='SNE', programme_type='nce')
        cls.dept = Department.objects.create(faculty=cls.faculty, name='NCE English', short_name='NCEN')
        cls.old = make_session('2024/2025', 2024)
        cls.now = make_session('2026/2027', 2026, active=True)
        cls.nce2, _ = Level.objects.get_or_create(name='NCE2', defaults={'display_name': 'NCE 2', 'order': 4, 'programme_type': 'nce'})
        user = User.objects.create_user(username='LCE/NCE/NCEN/25/0001', password='Test12345!', user_type='student',
                                        first_name='Ada', last_name='Lee', id_number='LCE/NCE/NCEN/25/0001', is_verified=True)
        StudentProfile.objects.update_or_create(user=user, defaults=dict(
            programme_type='nce', gender='F', faculty=cls.faculty, department=cls.dept, program='nce',
            admission_year='2025', current_level=cls.nce2, current_session=cls.now,
            state_of_origin='Taraba', local_government='Jalingo'))
        cls.student_user = user
        cls.tagged_old = Course.objects.create(code='ENG 211', title='Tagged old', credits=2, semester='first', academic_session=cls.old)
        cls.tagged_none = Course.objects.create(code='ENG 212', title='Tagged none', credits=2, semester='second')
        for c in (cls.tagged_old, cls.tagged_none):
            CourseOffering.objects.create(course=c, department=cls.dept, level=cls.nce2)
        hod = User.objects.create_user(username='hod1', password='Test12345!', user_type='staff', is_verified=True,
                                       first_name='Head', last_name='Dept')
        StaffProfile.objects.update_or_create(user=hod, defaults=dict(
            department=cls.dept, faculty=cls.faculty, is_head_of_department=True,
            staff_id='LCE/STF/9001', staff_type='academic', qualification='MSc',
            date_employed=datetime.date(2020, 1, 1)))
        cls.hod = hod

    def test_my_courses_shows_courses_whatever_session_they_carry(self):
        self.client.force_login(self.student_user)
        r = self.client.get(reverse('accounts:student_courses'))
        self.assertEqual(r.status_code, 200)
        html = r.content.decode()
        self.assertIn('ENG 211', html)
        self.assertIn('ENG 212', html)

    def test_registration_still_works_and_lands_in_the_students_session(self):
        from .models import PaymentTransaction, CourseRegistration
        student = StudentProfile.objects.get(user=self.student_user)
        PaymentTransaction.objects.create(
            student=student, payment_type='school_fees', amount=Decimal('60000'), reference='REG-SF',
            status='success', session=self.now.name, semester=student.current_semester)
        self.client.force_login(self.student_user)
        page = self.client.get(reverse('accounts:register_courses'))
        self.assertEqual(page.status_code, 200)
        html = page.content.decode()
        self.assertIn('ENG 211', html)   # tagged with an old session
        self.assertIn('ENG 212', html)   # tagged with no session
        r = self.client.post(reverse('accounts:register_courses'),
                             {'courses': [self.tagged_old.id, self.tagged_none.id]})
        self.assertEqual(r.status_code, 302)
        regs = CourseRegistration.objects.filter(student=student)
        self.assertEqual(regs.count(), 2)
        # registrations belong to the student's CURRENT session, not the course's tag
        self.assertEqual({x.academic_session_id for x in regs}, {self.now.id})

    def test_create_form_has_no_session_box(self):
        self.client.force_login(self.hod)
        html = self.client.get(reverse('accounts:create_course')).content.decode()
        self.assertNotIn('name="academic_session"', html)
        self.assertIn('name="semester"', html)

    def test_course_is_created_without_a_session(self):
        self.client.force_login(self.hod)
        r = self.client.post(reverse('accounts:create_course'), {
            'code': 'ENG 299', 'title': 'No session', 'description': '', 'credits': '2', 'semester': 'first',
            'departments': [self.dept.id], 'levels': [self.nce2.id]})
        self.assertEqual(r.status_code, 302)
        course = Course.objects.get(code='ENG 299')
        self.assertIsNone(course.academic_session)
        self.assertTrue(CourseOffering.objects.filter(course=course, department=self.dept, level=self.nce2).exists())

    def test_manage_page_has_no_session_column_or_filter(self):
        self.client.force_login(self.hod)
        r = self.client.get(reverse('accounts:manage_courses'))
        self.assertEqual(r.status_code, 200)
        html = r.content.decode()
        self.assertNotIn('filter-session', html)
        self.assertNotIn('All Sessions', html)
        self.assertIn('ENG 211', html)


class ProvostPortalTests(TestCase):
    """The provost sees students and results, view only. Nobody else gets in, and nothing can be changed."""
    make_student = classmethod(StudentResultsTests.make_student.__func__)
    add_result = StudentResultsTests.add_result
    seed_three_semesters = StudentResultsTests.seed_three_semesters

    @classmethod
    def setUpTestData(cls):
        StudentResultsTests.setUpTestData.__func__(cls)
        cls.provost = User.objects.create_user(username='prov', password='Pass-12345-xy', user_type='provost',
                                               is_verified=True, first_name='Pro', last_name='Vost')
        cls.pages = {
            'dashboard': reverse('accounts:provost_dashboard'),
            'students': reverse('accounts:provost_students'),
            'student': reverse('accounts:provost_student', args=[cls.student.id]),
            'results': reverse('accounts:provost_results'),
            'gpa': reverse('accounts:provost_gpa'),
        }

    def setUp(self):
        from django.core.cache import cache
        cache.clear()

    # ---- who can get in
    def test_login_page_and_provost_can_sign_in(self):
        self.assertEqual(self.client.get('/provost/').status_code, 200)
        r = self.client.post('/provost/', {'username': 'prov', 'password': 'Pass-12345-xy'})
        self.assertRedirects(r, self.pages['dashboard'], fetch_redirect_response=False)

    def test_other_account_types_cannot_sign_in_here(self):
        for t in ('student', 'staff', 'bursar', 'exam_officer', 'application_manager'):
            User.objects.create_user(username=f'x_{t}', password='Pass-12345-xy', user_type=t, is_verified=True)
            self.client.logout()
            r = self.client.post('/provost/', {'username': f'x_{t}', 'password': 'Pass-12345-xy'})
            self.assertEqual(r.status_code, 200, t)
            self.assertNotIn('_auth_user_id', self.client.session, t)

    def test_nobody_else_can_open_provost_pages(self):
        for t in ('student', 'staff', 'bursar', 'exam_officer', 'application_manager', 'admin', 'applicant'):
            self.client.force_login(User.objects.create_user(username=f'y_{t}', password='x', user_type=t, is_verified=True))
            for name, url in self.pages.items():
                r = self.client.get(url)
                self.assertEqual(r.status_code, 302, f'{t} {name}')
                self.assertIn('/provost/', r['Location'], f'{t} {name}')
            self.client.logout()
        for name, url in self.pages.items():
            self.assertEqual(self.client.get(url).status_code, 302, f'anonymous {name}')

    def test_provost_cannot_open_other_portals(self):
        self.client.force_login(self.provost)
        for url in (reverse('accounts:bursar_dashboard'), reverse('accounts:bursar_payroll'),
                    reverse('accounts:bursar_staff_salaries'), reverse('accounts:registrar_payments'),
                    reverse('accounts:registrar_staff'), reverse('accounts:registrar_create_staff'),
                    reverse('accounts:exam_officer_dashboard'), reverse('accounts:app_manager_dashboard')):
            r = self.client.get(url)
            self.assertNotEqual(r.status_code, 200, url)

    # ---- what the provost sees
    def test_every_page_opens(self):
        self.seed_three_semesters()
        self.client.force_login(self.provost)
        for name, url in self.pages.items():
            self.assertEqual(self.client.get(url).status_code, 200, name)

    def test_dashboard_counts(self):
        self.client.force_login(self.provost)
        r = self.client.get(self.pages['dashboard'])
        self.assertEqual(r.context['total_students'], StudentProfile.objects.count())
        self.assertEqual(r.context['nce_students'], StudentProfile.objects.filter(programme_type='nce').count())
        self.assertContains(r, 'Students by department')

    def test_students_list_links_to_the_student_record(self):
        self.client.force_login(self.provost)
        r = self.client.get(self.pages['students'])
        self.assertContains(r, self.student.user.id_number)
        self.assertContains(r, f'href="{self.pages["student"]}"')

    def test_registrar_student_list_is_unchanged(self):
        reg = User.objects.create_user(username='reg2', password='x', user_type='application_manager', is_verified=True)
        self.client.force_login(reg)
        r = self.client.get(reverse('accounts:registrar_students'))
        self.assertEqual(r.status_code, 200)
        self.assertNotContains(r, '/provost/')
        self.assertContains(r, 'Registrar')

    def test_student_record_shows_grades_not_scores(self):
        import re
        self.seed_three_semesters()
        recalculate_gpas(Course.objects.get(code='BED211'), self.s2)
        self.client.force_login(self.provost)
        r = self.client.get(self.pages['student'])
        html = r.content.decode()
        self.assertContains(r, 'BED211')
        self.assertContains(r, 'BED212')
        self.assertEqual(r.context['failed'], 1)
        text = re.sub(r'<(script|style).*?</\1>', ' ', html, flags=re.S)
        text = re.sub(r'<[^>]+>', ' ', text)
        for score in ('28', '62', '90', '25', '35', '41'):
            self.assertIsNone(re.search(rf'\b{score}(\.0)?\b', text), score)
        self.assertNotIn('Test score', html)

    def test_student_record_with_no_results_and_unknown_student(self):
        self.client.force_login(self.provost)
        self.assertContains(self.client.get(self.pages['student']), 'No results recorded')
        self.assertEqual(self.client.get(reverse('accounts:provost_student', args=[999999])).status_code, 404)

    def test_results_sheet_matches_the_registrars(self):
        self.seed_three_semesters()
        self.client.force_login(self.provost)
        q = {'session': self.s2.id, 'department': self.dept.id, 'level': self.nce2.id}
        row = self.client.get(self.pages['results'], q).context['rows'][0]
        self.assertEqual((row['passed'], row['failed'], row['remark']), ('BED211(A)', 'BED212(F)', 'Carry over'))

    # ---- view only, and nothing sensitive
    def test_view_only_no_money_no_staff_no_editing(self):
        self.seed_three_semesters()
        self.client.force_login(self.provost)
        for name, url in self.pages.items():
            html = self.client.get(url).content.decode()
            for banned in ('Payroll', 'Staff Salaries', 'Create staff', 'Make head', 'Make student', 'Create Student',
                           'Upload Result', 'name="test_score"', 'name="exam_score"'):
                self.assertNotIn(banned, html, f'{name}: {banned}')

    def test_posting_to_provost_pages_changes_nothing(self):
        self.seed_three_semesters()
        before = (Result.objects.count(), StudentProfile.objects.count(), User.objects.count())
        self.client.force_login(self.provost)
        for url in self.pages.values():
            self.client.post(url, {'first_name': 'Hacked', 'department': 1, 'grade': 'A'})
        self.assertEqual((Result.objects.count(), StudentProfile.objects.count(), User.objects.count()), before)
        self.student.user.refresh_from_db()
        self.assertNotEqual(self.student.user.first_name, 'Hacked')

    def test_logout_goes_back_to_provost_login(self):
        self.client.force_login(self.provost)
        r = self.client.get(reverse('accounts:logout'))
        self.assertRedirects(r, '/provost/', fetch_redirect_response=False)

    def test_provost_can_change_own_password(self):
        self.client.force_login(self.provost)
        page = self.client.get(reverse('accounts:change_password'))
        self.assertEqual(page.status_code, 200)
        self.assertContains(page, 'Provost')
        r = self.client.post(reverse('accounts:change_password'), {
            'old_password': 'Pass-12345-xy', 'new_password': 'Brand-New-Pass-7391', 'confirm_password': 'Brand-New-Pass-7391'})
        self.assertRedirects(r, self.pages['dashboard'], fetch_redirect_response=False)
        self.provost.refresh_from_db()
        self.assertTrue(self.provost.check_password('Brand-New-Pass-7391'))


class UploadCourseListTests(TestCase):
    """upload_course_list: preview changes nothing, commit adds courses and offerings, nothing is ever overwritten."""

    @classmethod
    def setUpTestData(cls):
        nce = Faculty.objects.create(name='NCE Education', short_name='NCE', programme_type='nce')
        deg = Faculty.objects.create(name='Faculty of Arts', short_name='ART', programme_type='degree')
        cls.pc = Department.objects.create(faculty=nce, name='Pol and CRS', short_name='NCPC')
        cls.ps = Department.objects.create(faculty=nce, name='Pol and English', short_name='NCPS')
        cls.be = Department.objects.create(faculty=nce, name='Business Ed', short_name='NCBE')
        cls.pol = Department.objects.create(faculty=deg, name='Political Science', short_name='POL')
        cls.nce2, _ = Level.objects.get_or_create(name='NCE2', defaults={'display_name': 'NCE 2', 'order': 4, 'programme_type': 'nce'})
        cls.l200, _ = Level.objects.get_or_create(name='200', defaults={'display_name': '200 Level', 'order': 12, 'programme_type': 'degree'})

    HEAD = 'code,title,credits,semester,departments,hold,note\n'

    def run_csv(self, body, commit=False, level='NCE2'):
        import os, tempfile
        from io import StringIO
        from django.core.management import call_command
        with tempfile.NamedTemporaryFile('w', suffix='.csv', delete=False, encoding='utf-8') as f:
            f.write(self.HEAD + body)
        out = StringIO()
        try:
            call_command('upload_course_list', f.name, level=level, commit=commit, stdout=out)
        finally:
            os.unlink(f.name)
        return out.getvalue()

    def test_preview_saves_nothing_and_commit_saves(self):
        body = 'POL 211,Intro to Classical Political Thought,1,first,NCPC;NCPS,,\nPOL 221,Modern Political Thought,1,second,NCPC,,\n'
        out = self.run_csv(body)
        self.assertIn('PREVIEW ONLY', out)
        self.assertEqual((Course.objects.count(), CourseOffering.objects.count()), (0, 0))
        out = self.run_csv(body, commit=True)
        self.assertIn('Done - saved.', out)
        self.assertEqual(Course.objects.count(), 2)
        self.assertEqual(CourseOffering.objects.count(), 3)             # one course offered to two departments
        c = Course.objects.get(code='POL 211')
        self.assertEqual((c.credits, c.semester, c.is_active), (1, 'first', True))
        self.assertIsNone(c.academic_session)
        self.assertEqual(set(c.offerings.values_list('department__short_name', flat=True)), {'NCPC', 'NCPS'})

    def test_preview_matches_the_real_run(self):
        body = 'POL 211,Intro,1,first,NCPC;NCPS,,\nPOL 212,Second,2,first,NCBE,,\n'
        preview = self.run_csv(body)
        real = self.run_csv(body, commit=True)
        for line in ('Courses:   2 new', 'Offerings: 3 new'):
            self.assertIn(line, preview)
            self.assertIn(line, real)

    def test_running_twice_adds_nothing(self):
        body = 'POL 211,Intro to Classical Political Thought,1,first,NCPC;NCPS,,\n'
        self.run_csv(body, commit=True)
        out = self.run_csv(body, commit=True)
        self.assertIn('Courses:   0 new, 1 already there', out)
        self.assertIn('Offerings: 0 new, 2 already there', out)
        self.assertEqual((Course.objects.count(), CourseOffering.objects.count()), (1, 2))

    def test_existing_course_is_reused_whatever_the_spacing_and_never_changed(self):
        old = Course.objects.create(code='POL211 ', title='Introduction to Classical Political Thought', credits=3, semester='first')
        CourseOffering.objects.create(course=old, department=self.pc, level=self.nce2)
        out = self.run_csv('POL 211,Introduction to Classical Political Thought,1,first,NCPC;NCPS,,\n', commit=True)
        self.assertEqual(Course.objects.count(), 1)
        old.refresh_from_db()
        self.assertEqual((old.code, old.credits), ('POL211 ', 3))      # untouched, even though the file says 1
        self.assertEqual(CourseOffering.objects.filter(course=old).count(), 2)   # only the missing offering was added
        self.assertIn('Offerings: 1 new, 1 already there', out)

    def test_code_owned_by_another_programme_gets_its_own_suffixed_code(self):
        deg = Course.objects.create(code='POL 211', title='Degree Political Theory', credits=3, semester='first')
        CourseOffering.objects.create(course=deg, department=self.pol, level=self.l200)
        self.run_csv('POL 211,Intro to Classical Political Thought,1,first,NCPC,,\n', commit=True)
        deg.refresh_from_db()
        self.assertEqual(deg.title, 'Degree Political Theory')
        new = Course.objects.get(code='POL 211_NCE')
        self.assertEqual(new.title, 'Intro to Classical Political Thought')
        self.assertEqual(list(new.offerings.values_list('department__short_name', flat=True)), ['NCPC'])
        self.assertFalse(CourseOffering.objects.filter(course=deg, department=self.pc).exists())
        self.run_csv('POL 211,Intro to Classical Political Thought,1,first,NCPS,,\n', commit=True)   # reuses the _NCE one
        self.assertEqual(Course.objects.filter(code__startswith='POL 211').count(), 2)

    def test_same_programme_code_with_a_different_title_is_held(self):
        other = Course.objects.create(code='POL 211', title='Totally Different Subject Here', credits=2, semester='first')
        CourseOffering.objects.create(course=other, department=self.ps, level=self.nce2)
        out = self.run_csv('POL 211,Introduction to Classical Political Thought,1,first,NCPC,,\n', commit=True)
        self.assertIn('Held back: 1', out)
        self.assertIn('already used by a different course', out)
        self.assertEqual(Course.objects.count(), 1)

    def test_bad_rows_are_held_and_good_rows_still_go(self):
        body = (
            'OK 101,Good course,2,first,NCPC,,\n'
            'BAD 1,No credits,,first,NCPC,,\n'
            'BAD 2,Bad semester,2,third,NCPC,,\n'
            'BAD 3,No department,2,first,,,\n'
            'BAD 4,Unknown department,2,first,NOPE,,\n'
            'BAD 5,Degree department,2,first,POL,,\n'
            'BAD 6,On hold,2,first,NCPC,waiting for the exam officer,\n'
            'BAD 7,Silly credits,99,first,NCPC,,\n'
        )
        out = self.run_csv(body, commit=True)
        self.assertEqual(list(Course.objects.values_list('code', flat=True)), ['OK 101'])
        self.assertIn('Held back: 7', out)
        for why in ('credits is missing', 'semester must be first or second', 'no department given',
                    "department 'NOPE' not found", "department 'POL' not found", 'waiting for the exam officer',
                    'not sensible'):
            self.assertIn(why, out)

    def test_all_means_every_department_of_that_programme_only(self):
        self.run_csv('GSE 211,General English III,1,first,ALL,,\n', commit=True)
        got = set(CourseOffering.objects.values_list('department__short_name', flat=True))
        self.assertEqual(got, {'NCPC', 'NCPS', 'NCBE'})                 # not the degree department

    def test_level_must_exist_and_file_must_have_the_columns(self):
        from django.core.management import CommandError
        with self.assertRaises(CommandError):
            self.run_csv('X 1,T,1,first,NCPC,,\n', level='NOPE')
        import os, tempfile
        from django.core.management import call_command
        with tempfile.NamedTemporaryFile('w', suffix='.csv', delete=False) as f:
            f.write('code,title\nX 1,T\n')
        try:
            with self.assertRaises(CommandError):
                call_command('upload_course_list', f.name, level='NCE2')
        finally:
            os.unlink(f.name)

    def test_the_real_nce2_list(self):
        """The packaged NCE 2 list: 73 courses ready, 19 on hold, nothing duplicated."""
        import csv, os
        from django.conf import settings
        path = os.path.join(settings.BASE_DIR, 'accounts', 'data', 'nce2_courses.csv')
        with open(path, newline='', encoding='utf-8') as f:
            rows = list(csv.DictReader(f))
        codes = [r['code'].replace(' ', '').upper() for r in rows]
        self.assertEqual(len(codes), len(set(codes)), 'a course appears twice in the list')
        live = [r for r in rows if not r['hold']]
        self.assertEqual((len(rows), len(live)), (92, 73))
        # every hold has a reason, and every live row is complete
        for r in live:
            self.assertTrue(r['credits'] and r['departments'] and r['semester'] in ('first', 'second'), r['code'])
        # run it against departments carrying the real short codes
        nce = Faculty.objects.get(short_name='NCE')
        for short in ('NCEN', 'NCHA', 'NCIS', 'NCMU', 'NCSC', 'NCAR', 'NCFU'):
            Department.objects.create(faculty=nce, name=short, short_name=short)
        from io import StringIO
        from django.core.management import call_command
        out = StringIO()
        call_command('upload_course_list', path, level='NCE2', commit=True, stdout=out)
        text = out.getvalue()
        self.assertIn('Held back: 19', text)
        self.assertEqual(Course.objects.count(), 73)
        self.assertEqual(CourseOffering.objects.filter(level=self.nce2).values('course', 'department').distinct().count(),
                         CourseOffering.objects.count())
        self.assertEqual(set(CourseOffering.objects.filter(course__code__startswith='ARB').values_list('department__short_name', flat=True)), {'NCAR'})
        self.assertEqual(set(CourseOffering.objects.filter(course__code__startswith='FLS1').values_list('department__short_name', flat=True)), {'NCFU'})
        again = StringIO()
        call_command('upload_course_list', path, level='NCE2', commit=True, stdout=again)
        self.assertIn('Courses:   0 new, 73 already there', again.getvalue())


class ExamOfficerCoursesTests(TestCase):
    """The exam officer adds courses, offers them to departments and levels, and stops or restarts them."""

    @classmethod
    def setUpTestData(cls):
        nce = Faculty.objects.create(name='NCE Education', short_name='NCE', programme_type='nce')
        deg = Faculty.objects.create(name='Faculty of Arts', short_name='ART', programme_type='degree')
        nd = Faculty.objects.create(name='School of Diploma', short_name='SDS', programme_type='nd')
        cls.pc = Department.objects.create(faculty=nce, name='Pol and CRS', short_name='NCPC')
        cls.ps = Department.objects.create(faculty=nce, name='Pol and English', short_name='NCPS')
        cls.be = Department.objects.create(faculty=nce, name='Business Ed', short_name='NCBE')
        cls.pol = Department.objects.create(faculty=deg, name='Political Science', short_name='POL')
        cls.dph = Department.objects.create(faculty=nd, name='Public Health', short_name='DPH')
        cls.nce1, _ = Level.objects.get_or_create(name='NCE1', defaults={'display_name': 'NCE 1', 'order': 3, 'programme_type': 'nce'})
        cls.nce2, _ = Level.objects.get_or_create(name='NCE2', defaults={'display_name': 'NCE 2', 'order': 4, 'programme_type': 'nce'})
        cls.l200, _ = Level.objects.get_or_create(name='200', defaults={'display_name': '200 Level', 'order': 12, 'programme_type': 'degree'})
        cls.nd1, _ = Level.objects.get_or_create(name='ND1', defaults={'display_name': 'ND 1', 'order': 1, 'programme_type': 'nd'})
        cls.officer = User.objects.create_user(username='eo_nce', password='x', user_type='exam_officer', is_verified=True)
        ExamOfficerProfile.objects.update_or_create(user=cls.officer, defaults=dict(staff_id='EXO-9', can_manage_nce=True))
        cls.degree_officer = User.objects.create_user(username='eo_deg', password='x', user_type='exam_officer', is_verified=True)
        ExamOfficerProfile.objects.update_or_create(user=cls.degree_officer, defaults=dict(staff_id='EXO-8', can_manage_degree=True))
        cls.url_list = reverse('accounts:exam_officer_courses')
        cls.url_add = reverse('accounts:exam_officer_add_courses')

    def setUp(self):
        self.client.force_login(self.officer)

    def post_add(self, rows, programme='nce', levels=None, depts=None, **extra):
        data = {'programme': programme, 'levels': [x.id for x in (levels or [self.nce2])],
                'departments': [x.id for x in (depts or [self.pc, self.ps])],
                'code': [r[0] for r in rows], 'title': [r[1] for r in rows],
                'credits': [r[2] for r in rows], 'semester': [r[3] if len(r) > 3 else 'first' for r in rows]}
        data.update(extra)
        return self.client.post(self.url_add, data)

    def make_course(self, code='POL 211', title='Intro to Classical Political Thought', credits=1, semester='first',
                    depts=None, level=None):
        c = Course.objects.create(code=code, title=title, credits=credits, semester=semester)
        for d in (depts if depts is not None else [self.pc]):
            CourseOffering.objects.create(course=c, department=d, level=level or self.nce2)
        return c

    # ---- who can open it
    def test_only_the_exam_officer_gets_in(self):
        c = self.make_course()
        urls = [self.url_list, self.url_add, reverse('accounts:exam_officer_course', args=[c.id])]
        posts = [reverse('accounts:exam_officer_course_edit', args=[c.id]), reverse('accounts:exam_officer_course_offer', args=[c.id]),
                 reverse('accounts:exam_officer_course_toggle', args=[c.id]),
                 reverse('accounts:exam_officer_offering_toggle', args=[c.id, c.offerings.first().id])]
        for t in ('student', 'staff', 'bursar', 'application_manager', 'provost', 'admin', 'applicant'):
            self.client.force_login(User.objects.create_user(username=f'z_{t}', password='x', user_type=t, is_verified=True))
            for u in urls:
                r = self.client.get(u)
                self.assertNotEqual(r.status_code, 200, f'{t} {u}')
            for u in posts:
                self.client.post(u, {'title': 'Hacked'})
            self.client.logout()
        self.assertEqual(self.client.get(self.url_list).status_code, 302)
        c.refresh_from_db()
        self.assertEqual((c.title, c.is_active, c.offerings.filter(is_active=True).count()), ('Intro to Classical Political Thought', True, 1))

    def test_sidebar_has_a_courses_link(self):
        r = self.client.get(reverse('accounts:exam_officer_dashboard'))
        self.assertContains(r, f'href="{self.url_list}"')

    # ---- the list
    def test_list_search_and_filters(self):
        self.make_course('POL 211', 'Classical Thought', depts=[self.pc, self.ps])
        self.make_course('BED 211', 'Financial Accounting', depts=[self.be])
        self.make_course('HAU 111', 'Hausa History', depts=[self.be], level=self.nce1)
        self.make_course('NOONE 1', 'Nobody Takes This', depts=[])
        names = lambda **q: sorted(c.code for c in self.client.get(self.url_list, q).context['page_obj'])
        self.assertEqual(names(), ['BED 211', 'HAU 111', 'NOONE 1', 'POL 211'])
        self.assertEqual(names(q='financ'), ['BED 211'])
        self.assertEqual(names(q='hau 1'), ['HAU 111'])
        self.assertEqual(names(level=self.nce1.id), ['HAU 111'])
        self.assertEqual(names(department=self.ps.id), ['POL 211'])
        self.assertEqual(names(department=self.be.id, level=self.nce2.id), ['BED 211'])   # one offering must match both
        self.assertEqual(names(status='nobody'), ['NOONE 1'])
        Course.objects.filter(code='BED 211').update(is_active=False)
        self.assertEqual(names(status='stopped'), ['BED 211'])
        self.assertContains(self.client.get(self.url_list), 'Not offered to anyone yet')

    def test_list_only_shows_the_officers_own_programmes(self):
        self.make_course('POL 211', depts=[self.pc])
        self.make_course('POL 311', 'Degree Political Theory', depts=[self.pol], level=self.l200)
        self.assertEqual([c.code for c in self.client.get(self.url_list).context['page_obj']], ['POL 211'])
        self.client.force_login(self.degree_officer)
        self.assertEqual([c.code for c in self.client.get(self.url_list).context['page_obj']], ['POL 311'])

    # ---- adding
    def test_add_several_courses_to_several_departments(self):
        r = self.post_add([('POL 211', 'Classical Thought', '1', 'first'), ('POL 221', 'Modern Thought', '2', 'second'), ('', '', '', 'first')])
        self.assertRedirects(r, self.url_list, fetch_redirect_response=False)
        self.assertEqual(Course.objects.count(), 2)
        self.assertEqual(CourseOffering.objects.count(), 4)
        c = Course.objects.get(code='POL 221')
        self.assertEqual((c.credits, c.semester, c.is_active, c.created_by), (2, 'second', True, self.officer))
        self.assertEqual(set(c.offerings.values_list('department__short_name', 'level__name')), {('NCPC', 'NCE2'), ('NCPS', 'NCE2')})

    def test_add_to_several_levels(self):
        self.post_add([('GSE 111', 'General English', '1')], levels=[self.nce1, self.nce2], depts=[self.pc])
        self.assertEqual(set(CourseOffering.objects.values_list('level__name', flat=True)), {'NCE1', 'NCE2'})

    def test_saving_twice_adds_nothing_new(self):
        rows = [('POL 211', 'Classical Thought', '1')]
        self.post_add(rows)
        self.post_add(rows)
        self.assertEqual((Course.objects.count(), CourseOffering.objects.count()), (1, 2))

    def test_mistakes_save_nothing_and_keep_what_was_typed(self):
        cases = {
            'no programme': dict(programme=''),
            'no level': dict(levels=[]),
            'no department': dict(depts=[]),
        }
        for label, kw in cases.items():
            kwargs = dict(kw)
            r = self.client.post(self.url_add, {
                'programme': kwargs.get('programme', 'nce'), 'levels': [] if 'levels' in kwargs else [self.nce2.id],
                'departments': [] if 'depts' in kwargs else [self.pc.id],
                'code': ['POL 211'], 'title': ['Classical Thought'], 'credits': ['1'], 'semester': ['first']})
            self.assertEqual(r.status_code, 200, label)
            self.assertEqual(Course.objects.count(), 0, label)
            self.assertContains(r, 'Classical Thought')
        for label, row in {'no title': ('POL 1', '', '2'), 'no code': ('', 'T', '2'), 'bad credits': ('POL 1', 'T', 'two'),
                           'huge credits': ('POL 1', 'T', '99'), 'zero credits': ('POL 1', 'T', '0')}.items():
            r = self.post_add([row])
            self.assertEqual(r.status_code, 200, label)
            self.assertEqual(Course.objects.count(), 0, label)
        self.assertEqual(self.post_add([('', '', '')]).status_code, 200)                      # nothing typed
        self.assertContains(self.post_add([('', '', '')]), 'Type at least one course')

    def test_one_bad_line_stops_the_whole_save(self):
        r = self.post_add([('POL 211', 'Classical Thought', '1'), ('POL 221', 'Modern Thought', 'x')])
        self.assertEqual((r.status_code, Course.objects.count()), (200, 0))
        self.assertContains(r, 'Type the credits as a number')
        self.assertContains(r, 'Nothing was saved')

    def test_a_clash_on_a_later_line_undoes_the_earlier_lines(self):
        self.make_course('POL 311', 'Totally Different Subject Here', depts=[self.be])
        r = self.post_add([('POL 211', 'Classical Thought', '1'), ('POL 311', 'Intro to Something Else', '1')])
        self.assertEqual(r.status_code, 200)
        self.assertEqual(sorted(Course.objects.values_list('code', flat=True)), ['POL 311'])      # POL 211 was not kept
        self.assertEqual(CourseOffering.objects.count(), 1)
        self.assertContains(r, 'already used by a different course')

    def test_same_code_typed_twice_is_refused(self):
        r = self.post_add([('POL 211', 'One', '1'), ('pol211', 'Two', '1')])
        self.assertEqual((r.status_code, Course.objects.count()), (200, 0))
        self.assertContains(r, 'typed twice')

    def test_level_or_department_from_another_programme_is_refused(self):
        for kw in (dict(levels=[self.l200]), dict(depts=[self.pol]), dict(levels=[self.nd1]), dict(depts=[self.dph])):
            r = self.post_add([('POL 211', 'Classical Thought', '1')], **kw)
            self.assertEqual((r.status_code, Course.objects.count(), CourseOffering.objects.count()), (200, 0, 0))
            self.assertContains(r, 'does not belong to NCE')

    def test_officer_with_several_programmes_still_cannot_mix_them(self):
        both = User.objects.create_user(username='eo_all', password='x', user_type='exam_officer', is_verified=True)
        ExamOfficerProfile.objects.update_or_create(user=both, defaults=dict(
            staff_id='EXO-7', can_manage_nce=True, can_manage_degree=True, can_manage_nd=True))
        self.client.force_login(both)
        for kw in (dict(levels=[self.l200]), dict(depts=[self.pol]), dict(levels=[self.nd1], depts=[self.dph])):
            r = self.post_add([('POL 211', 'Classical Thought', '1')], **kw)       # programme says NCE
            self.assertEqual((r.status_code, Course.objects.count(), CourseOffering.objects.count()), (200, 0, 0))
            self.assertContains(r, 'does not belong to NCE')
        c = self.make_course('POL 311', 'Other Course Here', depts=[self.pc])
        url = reverse('accounts:exam_officer_course_offer', args=[c.id])
        self.client.post(url, {'programme': 'nce', 'levels': [self.l200.id], 'departments': [self.pol.id]})
        self.assertEqual(c.offerings.count(), 1)

    def test_officer_cannot_add_for_a_programme_they_do_not_look_after(self):
        r = self.post_add([('POL 311', 'Degree Theory', '3')], programme='degree', levels=[self.l200], depts=[self.pol])
        self.assertEqual((r.status_code, Course.objects.count()), (200, 0))
        self.assertContains(r, 'not set up')
        self.client.force_login(self.degree_officer)
        self.post_add([('POL 311', 'Degree Theory', '3')], programme='degree', levels=[self.l200], depts=[self.pol])
        self.assertEqual(Course.objects.count(), 1)

    def test_existing_course_is_reused_and_a_clash_is_explained(self):
        old = self.make_course('POL 211', 'Classical Thought', credits=3, depts=[self.pc])
        self.post_add([('POL 211', 'Classical Thought', '1')], depts=[self.ps])              # same course: only the new offering
        self.assertEqual(Course.objects.count(), 1)
        old.refresh_from_db()
        self.assertEqual(old.credits, 3)                                                      # never changed
        self.assertEqual(old.offerings.count(), 2)
        r = self.post_add([('POL 211', 'Totally Different Subject Here', '1')])
        self.assertEqual((r.status_code, Course.objects.count()), (200, 1))
        self.assertContains(r, 'already used by a different course')

    def test_code_owned_by_a_degree_course_gets_its_own_nce_code_and_says_so(self):
        deg = self.make_course('POL 211', 'Degree Political Theory', credits=3, depts=[self.pol], level=self.l200)
        r = self.post_add([('POL 211', 'Classical Thought', '1')], depts=[self.pc], follow=False)
        self.assertEqual(Course.objects.filter(code='POL 211_NCE').count(), 1)
        deg.refresh_from_db()
        self.assertEqual(deg.title, 'Degree Political Theory')
        self.assertFalse(CourseOffering.objects.filter(course=deg, department=self.pc).exists())
        page = self.client.get(self.url_list)
        self.assertContains(page, 'POL 211_NCE')

    def test_a_stopped_offering_is_started_again_by_adding_it(self):
        c = self.make_course()
        o = c.offerings.get()
        o.is_active = False
        o.save()
        self.post_add([('POL 211', 'Intro to Classical Political Thought', '1')], depts=[self.pc])
        o.refresh_from_db()
        self.assertTrue(o.is_active)

    # ---- the course page
    def test_course_page_shows_offerings(self):
        c = self.make_course(depts=[self.pc, self.ps])
        r = self.client.get(reverse('accounts:exam_officer_course', args=[c.id]))
        self.assertEqual(r.status_code, 200)
        self.assertContains(r, 'Pol and CRS')
        self.assertContains(r, 'Pol and English')
        self.assertContains(r, 'Who takes this course')

    def test_degree_officer_cannot_open_an_nce_course(self):
        c = self.make_course(depts=[self.pc])
        self.client.force_login(self.degree_officer)
        self.assertEqual(self.client.get(reverse('accounts:exam_officer_course', args=[c.id])).status_code, 404)
        self.client.post(reverse('accounts:exam_officer_course_toggle', args=[c.id]))
        self.client.post(reverse('accounts:exam_officer_course_edit', args=[c.id]), {'title': 'Hacked'})
        c.refresh_from_db()
        self.assertEqual((c.is_active, c.title), (True, 'Intro to Classical Political Thought'))

    def test_offer_to_more_departments_and_levels(self):
        c = self.make_course(depts=[self.pc])
        url = reverse('accounts:exam_officer_course_offer', args=[c.id])
        self.client.post(url, {'programme': 'nce', 'levels': [self.nce2.id, self.nce1.id], 'departments': [self.pc.id, self.be.id]})
        self.assertEqual(c.offerings.count(), 4)                                              # the old one is not doubled
        self.client.post(url, {'programme': 'nce', 'levels': [self.nce2.id], 'departments': [self.pc.id]})
        self.assertEqual(c.offerings.count(), 4)

    def test_offer_refuses_other_programmes_and_empty_ticks(self):
        c = self.make_course(depts=[self.pc])
        url = reverse('accounts:exam_officer_course_offer', args=[c.id])
        self.client.post(url, {'programme': 'nce', 'levels': [self.nce2.id], 'departments': [self.pol.id]})
        self.client.post(url, {'programme': 'degree', 'levels': [self.l200.id], 'departments': [self.pol.id]})   # not their programme
        self.client.post(url, {'programme': 'nce', 'levels': [], 'departments': [self.be.id]})
        self.assertEqual(c.offerings.count(), 1)

    def test_stop_and_start_an_offering_and_a_course(self):
        c = self.make_course(depts=[self.pc, self.ps])
        o = c.offerings.get(department=self.pc)
        self.client.post(reverse('accounts:exam_officer_offering_toggle', args=[c.id, o.id]))
        o.refresh_from_db()
        self.assertFalse(o.is_active)
        self.client.post(reverse('accounts:exam_officer_offering_toggle', args=[c.id, o.id]))
        o.refresh_from_db()
        self.assertTrue(o.is_active)
        self.client.post(reverse('accounts:exam_officer_course_toggle', args=[c.id]))
        c.refresh_from_db()
        self.assertFalse(c.is_active)
        self.client.post(reverse('accounts:exam_officer_course_toggle', args=[c.id]))
        c.refresh_from_db()
        self.assertTrue(c.is_active)
        self.assertEqual(Course.objects.count(), 1)                                           # nothing deleted

    def test_cannot_toggle_an_offering_of_another_course(self):
        a, b = self.make_course('A 1', 'Aaa Aaa'), self.make_course('B 1', 'Bbb Bbb')
        self.client.post(reverse('accounts:exam_officer_offering_toggle', args=[a.id, b.offerings.get().id]))
        self.assertTrue(b.offerings.get().is_active)

    def test_changes_need_a_post(self):
        c = self.make_course()
        for name, args in (('exam_officer_course_edit', [c.id]), ('exam_officer_course_offer', [c.id]),
                           ('exam_officer_course_toggle', [c.id]), ('exam_officer_offering_toggle', [c.id, c.offerings.get().id])):
            self.assertEqual(self.client.get(reverse(f'accounts:{name}', args=args)).status_code, 405, name)

    # ---- editing
    def test_unused_course_can_be_fully_edited(self):
        c = self.make_course()
        r = self.client.post(reverse('accounts:exam_officer_course_edit', args=[c.id]),
                             {'code': 'POL 299', 'title': 'New Title', 'credits': '3', 'semester': 'second', 'description': 'note'})
        c.refresh_from_db()
        self.assertEqual((c.code, c.title, c.credits, c.semester, c.description), ('POL 299', 'New Title', 3, 'second', 'note'))

    def test_course_with_results_is_locked_except_the_title(self):
        c = self.make_course()
        # a registration is enough to lock it
        fac = self.pc.faculty
        user = User.objects.create_user(username='LCE/X/1', password='x', user_type='student', id_number='LCE/X/1', is_verified=True)
        StudentProfile.objects.update_or_create(user=user, defaults=dict(
            programme_type='nce', gender='F', faculty=fac, department=self.pc, program='nce', admission_year='2025',
            current_level=self.nce2, state_of_origin='Taraba', local_government='Jalingo'))
        CourseRegistration.objects.create(student=StudentProfile.objects.get(user=user), course=c, status='registered')
        page = self.client.get(reverse('accounts:exam_officer_course', args=[c.id]))
        self.assertContains(page, 'are locked')
        self.client.post(reverse('accounts:exam_officer_course_edit', args=[c.id]),
                         {'code': 'HACK 1', 'title': 'Better Title', 'credits': '9', 'semester': 'second'})
        c.refresh_from_db()
        self.assertEqual((c.code, c.credits, c.semester, c.title), ('POL 211', 1, 'first', 'Better Title'))

    def test_edit_cannot_take_another_courses_code_or_empty_the_title(self):
        a, b = self.make_course('A 1', 'Aaa Aaa'), self.make_course('B 1', 'Bbb Bbb')
        self.client.post(reverse('accounts:exam_officer_course_edit', args=[a.id]),
                         {'code': 'b1', 'title': 'Aaa Aaa', 'credits': '1', 'semester': 'first'})
        a.refresh_from_db()
        self.assertEqual(a.code, 'A 1')
        self.client.post(reverse('accounts:exam_officer_course_edit', args=[a.id]), {'code': 'A 1', 'title': '  ', 'credits': '1', 'semester': 'first'})
        a.refresh_from_db()
        self.assertEqual(a.title, 'Aaa Aaa')


class MobileMenuTests(TestCase):
    """The phone menu button works on every dashboard. It must not depend on Preline's hs-overlay-open style,
    which this site does not have: with it the menu opened but stayed off the screen."""

    @classmethod
    def setUpTestData(cls):
        nce = Faculty.objects.create(name='NCE Education', short_name='NCE', programme_type='nce')
        cls.dept = Department.objects.create(faculty=nce, name='Pol and CRS', short_name='NCPC')
        cls.nce2, _ = Level.objects.get_or_create(name='NCE2', defaults={'display_name': 'NCE 2', 'order': 4, 'programme_type': 'nce'})
        cls.session = make_session('2026/2027', 2026, active=True)
        users = {}
        for t in ('student', 'staff', 'exam_officer', 'bursar', 'application_manager', 'provost', 'admin'):
            users[t] = User.objects.create_user(username=f'mm_{t}', password='x', user_type=t, is_verified=True,
                                                first_name='Demo', last_name=t, id_number=f'LCE/MM/{t}' if t == 'student' else None)
        StudentProfile.objects.update_or_create(user=users['student'], defaults=dict(
            programme_type='nce', gender='F', faculty=nce, department=cls.dept, program='nce', admission_year='2025',
            current_level=cls.nce2, current_session=cls.session, state_of_origin='Taraba', local_government='Jalingo'))
        StaffProfile.objects.update_or_create(user=users['staff'], defaults=dict(
            department=cls.dept, faculty=nce, staff_id='MM-S', staff_type='academic', qualification='MSc',
            date_employed=datetime.date(2020, 1, 1)))
        ExamOfficerProfile.objects.update_or_create(user=users['exam_officer'], defaults=dict(staff_id='MM-E', can_manage_nce=True))
        cls.users = users
        cls.dashboards = {
            'student': reverse('dashboard:student_dashboard'), 'staff': reverse('dashboard:staff_dashboard'),
            'exam_officer': reverse('accounts:exam_officer_dashboard'), 'bursar': reverse('accounts:bursar_dashboard'),
            'application_manager': reverse('accounts:app_manager_dashboard'), 'provost': reverse('accounts:provost_dashboard'),
            'admin': reverse('dashboard:admin_dashboard'),
        }

    def test_every_dashboard_has_the_button_the_sidebar_and_the_menu_script(self):
        for t, url in self.dashboards.items():
            self.client.force_login(self.users[t])
            r = self.client.get(url, follow=True)
            self.assertEqual(r.status_code, 200, t)
            html = r.content.decode()
            self.assertIn('id="application-sidebar-brand"', html, t)
            self.assertIn('data-sidebar-toggle', html, t)
            self.assertIn('id="headerCollapse"', html, t)
            self.assertIn("classList.add('sidebar-open')", html, t)         # the script that slides the menu in
            self.assertIn('#application-sidebar-brand.sidebar-open', html, t)  # and the style that shows it
            self.client.logout()

    def test_the_button_is_not_left_to_preline(self):
        self.client.force_login(self.users['bursar'])
        html = self.client.get(self.dashboards['bursar']).content.decode()
        self.assertNotIn('data-hs-overlay', html)
