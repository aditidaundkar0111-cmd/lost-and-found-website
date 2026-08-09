from pathlib import Path
import py_compile
p = Path(__file__).resolve().parents[1]
errors = False
for f in p.rglob('*.py'):
    try:
        py_compile.compile(str(f), doraise=True)
    except py_compile.PyCompileError as e:
        print('COMPILE ERROR:', f)
        print(e)
        errors = True
if not errors:
    print('All python files compiled successfully')
else:
    raise SystemExit(1)
