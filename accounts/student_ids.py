"""The standard student ID number, so IDs stay consistent however a student is created.

    Degree  LCE/<DEPT>/<YY>U/<NNNN>        e.g. LCE/CS/25U/0033
    ND      LCE/DIP/<DEPT>/<YY>/<NNNN>     e.g. LCE/DIP/PH/25/0007
    NCE     LCE/NCE/<DEPT>/<YY>/<NNNN>     e.g. LCE/NCE/ISS/25/0001

<YY> is the year of admission and <NNNN> is the next free number for that department and year.
"""
from .models import User

# The code each department uses inside its IDs (matches the IDs already issued).
# A department not listed here uses its own short name.
ID_CODES = {
    # Degree
    'CSC': 'CS', 'HED': 'HE', 'BED': 'BE', 'STA': 'STA', 'ENG': 'ENG', 'CRS': 'CRS', 'ACC': 'ACC',
    'BUS': 'BUA', 'PAD': 'PU', 'PUB': 'PU', 'ECO': 'ECO', 'POL': 'PSC', 'SOC': 'SOC',
    # ND (Diploma)
    'DPH': 'PH', 'DCS': 'CMP',
    # NCE
    'NCBE': 'BED', 'NCIS': 'ISS', 'NCEN': 'ELIS', 'NCHA': 'ISHL', 'NCMU': 'MLHL', 'NCPC': 'PSCR',
    'NCPS': 'PSEL', 'NCSC': 'SSCR',
}


def id_prefix(department, year):
    """The fixed part of the ID for a department and admission year (a number such as 2026)."""
    short = (department.short_name or '').strip().upper()
    code = ID_CODES.get(short, short)
    yy = f"{int(year) % 100:02d}"
    programme = department.faculty.programme_type
    if programme == 'nd':
        return f"LCE/DIP/{code}/{yy}/"
    if programme == 'nce':
        return f"LCE/NCE/{code}/{yy}/"
    return f"LCE/{code}/{yy}U/"


def next_student_id(department, year):
    """The next unused ID for this department and year, e.g. LCE/CS/26U/0007."""
    prefix = id_prefix(department, year)
    highest = 0
    for existing in User.objects.filter(id_number__istartswith=prefix).values_list('id_number', flat=True):
        tail = existing[len(prefix):]
        if tail.isdigit():
            highest = max(highest, int(tail))
    return f"{prefix}{highest + 1:04d}"
