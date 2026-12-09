from django.conf import settings


def feature_flags(request):
    return {
        'STAFF_RESULT_UPLOAD_ENABLED': settings.STAFF_RESULT_UPLOAD_ENABLED,
        'HOD_CREATE_STUDENT_ENABLED': settings.HOD_CREATE_STUDENT_ENABLED,
    }
