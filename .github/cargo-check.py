"""Emit compact test results in the GitHub Checks API as well as raw runner logs."""
import re
import subprocess
import sys

cmd = ['cargo', *sys.argv[1:]]
with subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                      text=True, errors='replace') as task:
    passed = ignored = failed = 0
    for line in task.stdout:
        print(line, end='')
        match = re.match(r'test result: \w+\. (\d+) passed; (\d+) failed; (\d+) ignored;', line)
        if match:
            passed += int(match[1])
            failed += int(match[2])
            ignored += int(match[3])
        if re.search(r'\.\.\. FAILED|panicked at|assertion .*failed|^error|^Error:|^ValueError:|^AssertionError:|^\s*(left|right):', line):
            detail = line.strip()[:420].replace('%', '%25').replace('\r', '%0D')
            print('::error::' + detail)
    code = task.wait()
    if cmd[1] == 'test':
        print(f'::notice::{" ".join(cmd)} finished with {passed} passed, {failed} failed and {ignored} ignored')
    sys.exit(code)
