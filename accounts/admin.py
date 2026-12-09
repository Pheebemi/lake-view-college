from django import forms
from django.contrib import admin, messages
from django.contrib.auth import password_validation
from django.contrib.auth.admin import UserAdmin as DefaultUserAdmin
from django.contrib.auth.hashers import make_password
from django.core.exceptions import PermissionDenied, ValidationError
from django.shortcuts import redirect
from django.template.response import TemplateResponse
from django.urls import path, reverse
from .models import (User, StaffProfile, StudentProfile, AcademicRecord, PaymentTransaction,
    Faculty, Department, Course, CourseOffering, CourseRegistration, Enrollment,
    Verification, AcademicSession, Level, FeeStructure,
    ExamOfficerProfile, Result, SemesterGPA, ResultAccessCode, OtherFee, BursarProfile, StaffSalary, SalaryPayment)

# Each password hash takes a fraction of a second; hashing a few hundred in one
# request would exceed the host's request timeout, so ID-number resets run in batches.
PASSWORD_RESET_BATCH_SIZE = 40
PASSWORD_RESET_QUEUE_KEY = 'student_password_reset_queue'


class StudentPasswordResetForm(forms.Form):
    MODE_ID = 'id_number'
    MODE_UNIVERSAL = 'universal'
    mode = forms.ChoiceField(
        choices=[
            (MODE_ID, "Each student's own ID number (e.g. LCE/NCE/BED/24/0001)"),
            (MODE_UNIVERSAL, 'The same password for every selected student'),
        ],
        widget=forms.RadioSelect,
        initial=MODE_ID,
    )
    universal_password = forms.CharField(required=False, widget=forms.TextInput(attrs={'autocomplete': 'off'}))

    def clean(self):
        cleaned = super().clean()
        if cleaned.get('mode') == self.MODE_UNIVERSAL:
            password = cleaned.get('universal_password', '')
            if not password:
                self.add_error('universal_password', 'Enter the password to give every selected student.')
            else:
                try:
                    password_validation.validate_password(password)
                except ValidationError as e:
                    self.add_error('universal_password', e)
        return cleaned


# Customizing the User Admin
@admin.register(User)
class UserAdmin(DefaultUserAdmin):
    model = User
    # Fields to display in the user list view
    list_display = ('username', 'email', 'user_type', 'id_number', 'is_verified')
    list_filter = ('user_type', 'is_verified')
    search_fields = ('username', 'email', 'id_number')
    actions = ['reset_student_passwords']

    def get_actions(self, request):
        actions = super().get_actions(request)
        if not request.user.is_superuser:
            actions.pop('reset_student_passwords', None)
        return actions

    def get_urls(self):
        custom = [
            path('reset-student-passwords/progress/',
                 self.admin_site.admin_view(self.reset_student_passwords_progress),
                 name='accounts_user_reset_passwords_progress'),
        ]
        return custom + super().get_urls()

    @admin.action(description='Reset passwords of selected students')
    def reset_student_passwords(self, request, queryset):
        if not request.user.is_superuser:
            raise PermissionDenied
        students = queryset.filter(user_type='student')
        skipped_non_students = queryset.exclude(user_type='student').count()
        missing_id = students.filter(id_number__isnull=True) | students.filter(id_number='')

        form = StudentPasswordResetForm(request.POST if 'confirm' in request.POST else None)
        if 'confirm' in request.POST and form.is_valid():
            if form.cleaned_data['mode'] == StudentPasswordResetForm.MODE_UNIVERSAL:
                hashed = make_password(form.cleaned_data['universal_password'])
                ids = list(students.values_list('pk', flat=True))
                User.objects.filter(pk__in=ids, user_type='student').update(password=hashed)
                for user in User.objects.filter(pk__in=ids):
                    self.log_change(request, user, 'Password reset by admin to the shared student password.')
                self.message_user(request, f'Reset {len(ids)} student password(s) to the password you chose.', messages.SUCCESS)
                if skipped_non_students:
                    self.message_user(request, f'Skipped {skipped_non_students} selected account(s) that are not students.', messages.WARNING)
                return None

            ids = list(students.exclude(pk__in=missing_id.values('pk')).values_list('pk', flat=True))
            request.session[PASSWORD_RESET_QUEUE_KEY] = {
                'pending': ids, 'total': len(ids), 'done': 0,
                'skipped_non_students': skipped_non_students, 'skipped_missing_id': missing_id.count(),
            }
            return redirect('admin:accounts_user_reset_passwords_progress')

        context = {
            **self.admin_site.each_context(request),
            'title': 'Reset student passwords',
            'opts': self.model._meta,
            'form': form,
            'queryset': queryset,
            'student_count': students.count(),
            'skipped_non_students': skipped_non_students,
            'missing_id_count': missing_id.count(),
            'action_checkbox_name': admin.helpers.ACTION_CHECKBOX_NAME,
            # Re-post only what was ticked (at most one changelist page); with select_across Django
            # rebuilds the full filtered queryset, keeping the form under DATA_UPLOAD_MAX_NUMBER_FIELDS.
            'selected_ids': request.POST.getlist(admin.helpers.ACTION_CHECKBOX_NAME),
            'select_across': request.POST.get('select_across') == '1',
        }
        return TemplateResponse(request, 'admin/accounts/user/reset_student_passwords.html', context)

    def reset_student_passwords_progress(self, request):
        if not request.user.is_superuser:
            raise PermissionDenied
        queue = request.session.get(PASSWORD_RESET_QUEUE_KEY)
        changelist = reverse('admin:accounts_user_changelist')
        if not queue:
            return redirect(changelist)

        batch, queue['pending'] = queue['pending'][:PASSWORD_RESET_BATCH_SIZE], queue['pending'][PASSWORD_RESET_BATCH_SIZE:]
        users = list(User.objects.filter(pk__in=batch, user_type='student').exclude(id_number__isnull=True).exclude(id_number=''))
        for user in users:
            user.set_password(user.id_number)
        User.objects.bulk_update(users, ['password'])
        for user in users:
            self.log_change(request, user, 'Password reset by admin to the student ID number.')
        queue['done'] += len(users)
        request.session[PASSWORD_RESET_QUEUE_KEY] = queue

        if queue['pending']:
            context = {
                **self.admin_site.each_context(request),
                'title': 'Resetting student passwords',
                'opts': self.model._meta,
                'done': queue['done'],
                'total': queue['total'],
                'percent': int(queue['done'] * 100 / queue['total']) if queue['total'] else 100,
            }
            return TemplateResponse(request, 'admin/accounts/user/reset_student_passwords_progress.html', context)

        del request.session[PASSWORD_RESET_QUEUE_KEY]
        self.message_user(request, f"Reset {queue['done']} student password(s) to each student's ID number.", messages.SUCCESS)
        if queue['skipped_missing_id']:
            self.message_user(request, f"Skipped {queue['skipped_missing_id']} student(s) with no ID number.", messages.WARNING)
        if queue['skipped_non_students']:
            self.message_user(request, f"Skipped {queue['skipped_non_students']} selected account(s) that are not students.", messages.WARNING)
        return redirect(changelist)

    # Sections for editing a user
    fieldsets = (
        (None, {
            'fields': ('username', 'password', 'email', 'user_type', 'id_number', 'is_verified')
        }),
        ('Personal Info', {
            'fields': ('first_name', 'last_name', 'phone_number', 'profile_picture')
        }),
        ('Permissions', {
            'fields': ('is_active', 'is_staff', 'is_superuser', 'groups', 'user_permissions')
        }),
        ('Important Dates', {
            'fields': ('last_login', 'date_joined')
        }),
    )

    # Fields for creating a new user
    add_fieldsets = (
        (None, {
            'classes': ('wide',),
            'fields': ('username', 'email', 'user_type', 'id_number', 'password1', 'password2')
        }),
    )

    ordering = ('username',)  # Default ordering

# Customizing StudentProfile Admin
@admin.register(StudentProfile)
class StudentProfileAdmin(admin.ModelAdmin):
    list_display = ['user', 'programme_type', 'faculty', 'department', 'current_level', 'current_semester', 'current_session', 'cgpa']
    search_fields = ['user__username', 'user__id_number', 'user__email']
    list_filter = ('programme_type', 'faculty', 'department', 'current_level', 'current_semester', 'current_session', 'state_of_origin')
    ordering = ('user__username',)
    list_editable = ('current_level', 'current_semester', 'current_session', 'cgpa')

    def formfield_for_foreignkey(self, db_field, request, **kwargs):
        if db_field.name in ('faculty', 'department', 'current_level'):
            obj = getattr(request, '_student_profile_obj', None)
            if obj and hasattr(obj, 'programme_type') and obj.programme_type:
                if db_field.name == 'faculty':
                    kwargs['queryset'] = Faculty.objects.filter(programme_type=obj.programme_type).order_by('name')
                elif db_field.name == 'department':
                    kwargs['queryset'] = Department.objects.filter(faculty__programme_type=obj.programme_type).select_related('faculty').order_by('name')
                elif db_field.name == 'current_level':
                    kwargs['queryset'] = Level.objects.filter(programme_type=obj.programme_type).order_by('order')
        return super().formfield_for_foreignkey(db_field, request, **kwargs)

    def get_form(self, request, obj=None, **kwargs):
        request._student_profile_obj = obj
        return super().get_form(request, obj, **kwargs)

# Customizing StaffProfile Admin
@admin.register(StaffProfile)
class StaffProfileAdmin(admin.ModelAdmin):
    list_display = ('user', 'staff_id', 'faculty', 'department', 'staff_type', 'is_head_of_department')
    list_filter = ('faculty', 'department', 'staff_type', 'is_head_of_department')
    search_fields = ('user__username', 'staff_id', 'user__email')

# Faculty Admin
@admin.register(Faculty)
class FacultyAdmin(admin.ModelAdmin):
    list_display = ('name', 'short_name', 'programme_type', 'created_at')
    list_filter = ('programme_type',)
    search_fields = ('name', 'short_name')

# Department Admin
@admin.register(Department)
class DepartmentAdmin(admin.ModelAdmin):
    list_display = ('name', 'short_name', 'faculty', 'created_at')
    list_filter = ('faculty',)
    search_fields = ('name', 'short_name', 'faculty__name')

# Course Admin
@admin.register(Course)
class CourseAdmin(admin.ModelAdmin):
    list_display = ('code', 'title', 'academic_session', 'semester', 'credits', 'is_active', 'created_at', 'offering_count')
    search_fields = ('code', 'title')
    list_filter = ('academic_session', 'semester', 'is_active')
    list_editable = ('is_active',)

    def offering_count(self, obj):
        return obj.offerings.count()
    offering_count.short_description = 'Departments Offering'

# Course Offering Admin
@admin.register(CourseOffering)
class CourseOfferingAdmin(admin.ModelAdmin):
    list_display = ('course', 'department', 'level', 'is_active', 'created_at')
    search_fields = ('course__code', 'course__title', 'department__name', 'level__display_name')
    list_filter = ('department', 'level', 'is_active', 'course__academic_session')
    list_editable = ('is_active',)

    def get_queryset(self, request):
        return super().get_queryset(request).select_related('course', 'department', 'level')

@admin.register(CourseRegistration)
class CourseRegistrationAdmin(admin.ModelAdmin):
    list_display = ('student', 'course', 'registration_date', 'status')
    search_fields = ('student__username', 'course__title')
    list_filter = ('status',)

# AcademicRecord Admin
@admin.register(AcademicRecord)
class AcademicRecordAdmin(admin.ModelAdmin):
    list_display = ('student', 'semester', 'year', 'semester_gpa')
    list_filter = ('semester', 'year')
    search_fields = ('student__user__username', 'student__user__id_number')

# Enrollment Admin
@admin.register(Enrollment)
class EnrollmentAdmin(admin.ModelAdmin):
    list_display = ('student', 'course', 'semester', 'year', 'grade')
    list_filter = ('semester', 'year', 'grade')
    search_fields = ('student__user__username', 'course__course_name')

# Verification Admin
@admin.register(Verification)
class VerificationAdmin(admin.ModelAdmin):
    list_display = ('user', 'verification_type', 'is_verified', 'verification_date', 'verified_by')
    list_filter = ('is_verified', 'verification_type')
    search_fields = ('user__username', 'verified_by__user__username')

@admin.register(PaymentTransaction)
class PaymentTransactionAdmin(admin.ModelAdmin):
    list_display = ['student', 'payment_type', 'amount', 'reference', 'status', 'session']
    search_fields = ('student__user__username', 'student__user__id_number', 'session', 'semester')
    list_filter = ('status', 'session', 'semester', 'payment_type')
    list_editable = ('status',)

# Academic Session Admin
@admin.register(AcademicSession)
class AcademicSessionAdmin(admin.ModelAdmin):
    list_display = ('name', 'start_year', 'end_year', 'session_type', 'is_active', 'start_date', 'end_date')
    list_filter = ('session_type', 'is_active', 'start_year')
    search_fields = ('name',)
    ordering = ('-start_year', '-end_year')

    def get_queryset(self, request):
        return super().get_queryset(request).order_by('-start_year', '-end_year')

# Level Admin
@admin.register(Level)
class LevelAdmin(admin.ModelAdmin):
    list_display = ('name', 'display_name', 'programme_type', 'order', 'is_active')
    list_filter = ('programme_type', 'is_active',)
    search_fields = ('name', 'display_name')
    ordering = ('order',)

# Fee Structure Admin
@admin.register(FeeStructure)
class FeeStructureAdmin(admin.ModelAdmin):
    list_display = ('academic_session', 'department', 'level', 'amount')
    list_filter = ('academic_session', 'department', 'level')
    search_fields = ('academic_session__name', 'department__name', 'level__display_name')
    ordering = ('academic_session', 'department', 'level')
    list_editable = ('amount',)


# Exam Officer Profile Admin
@admin.register(ExamOfficerProfile)
class ExamOfficerProfileAdmin(admin.ModelAdmin):
    list_display = ('user', 'staff_id', 'can_manage_degree', 'can_manage_nd', 'can_manage_nce')
    list_filter = ('can_manage_degree', 'can_manage_nd', 'can_manage_nce')
    search_fields = ('user__username', 'user__email', 'staff_id')
    list_editable = ('can_manage_degree', 'can_manage_nd', 'can_manage_nce')


# Result Admin
@admin.register(Result)
class ResultAdmin(admin.ModelAdmin):
    list_display = ('student', 'course', 'test_score', 'exam_score', 'total_score', 'grade', 'grade_point', 'academic_session', 'semester', 'level', 'uploaded_by')
    list_filter = ('academic_session', 'semester', 'grade', 'level')
    search_fields = ('student__user__username', 'student__user__id_number', 'course__code', 'course__title')
    readonly_fields = ('total_score', 'grade', 'grade_point', 'uploaded_at')
    ordering = ('-uploaded_at',)


# SemesterGPA Admin
@admin.register(SemesterGPA)
class SemesterGPAAdmin(admin.ModelAdmin):
    list_display = ('student', 'academic_session', 'semester', 'level', 'gpa', 'cgpa', 'total_credits')
    list_filter = ('academic_session', 'semester', 'level')
    search_fields = ('student__user__username', 'student__user__id_number')
    ordering = ('-academic_session__start_year', 'student__user__username')


@admin.register(ResultAccessCode)
class ResultAccessCodeAdmin(admin.ModelAdmin):
    list_display = ('student', 'academic_session', 'code', 'used_at', 'generated_by', 'created_at')
    list_filter = ('academic_session', 'student__programme_type')
    search_fields = ('code', 'student__user__id_number', 'student__user__first_name', 'student__user__last_name')
    raw_id_fields = ('student', 'generated_by')
    readonly_fields = ('created_at',)


@admin.register(OtherFee)
class OtherFeeAdmin(admin.ModelAdmin):
    list_display = ('name', 'academic_session', 'amount', 'programme_type', 'department', 'level', 'is_compulsory')
    list_filter = ('academic_session', 'programme_type', 'is_compulsory')
    search_fields = ('name',)


@admin.register(BursarProfile)
class BursarProfileAdmin(admin.ModelAdmin):
    list_display = ('user', 'staff_id', 'is_active', 'date_assigned')
    search_fields = ('staff_id', 'user__username', 'user__first_name', 'user__last_name')


@admin.register(StaffSalary)
class StaffSalaryAdmin(admin.ModelAdmin):
    list_display = ('staff', 'monthly_amount', 'updated_at')
    search_fields = ('staff__staff_id', 'staff__user__first_name', 'staff__user__last_name')


@admin.register(SalaryPayment)
class SalaryPaymentAdmin(admin.ModelAdmin):
    list_display = ('staff_name', 'staff_id_number', 'year', 'month', 'amount', 'method', 'paid_on')
    list_filter = ('year', 'month', 'method')
    search_fields = ('staff_name', 'staff_id_number')
