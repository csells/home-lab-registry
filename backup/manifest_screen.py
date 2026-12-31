import re,io
from exporters import purge_filter
from hourly_recovery import check
PATTERN=rb'-----BEGIN [A-Z ]*PRIVATE|(?:sk-(?:proj-)?|gh[pousr]_|xox[baprs]-)[A-Za-z0-9_-]{22,}|(?:bearer|password|api[_-]?key|access[_-]?token)\s*["\x27:= ]+[^ \n"\x27]{12,}'
def screen(raw,tokens):
    check(isinstance(raw,bytes) and 0<len(raw)<=32*1024**2,'manifest-bound')
    check(not purge_filter.mentions_in(io.BytesIO(raw),tokens),'policy-rejected')
    check(not re.search(PATTERN,raw,re.I),'privacy-refusal')
