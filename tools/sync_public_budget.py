"""Build-time sync/check for identical budget code in both standalone CLIs."""
import argparse
from pathlib import Path

START = '# BEGIN GENERATED P19 API BUDGET\n'
END = '# END GENERATED P19 API BUDGET\n'
ROOT = Path(__file__).resolve().parent


def block(text):
    if text.count(START) != 1 or text.count(END) != 1 or text.index(END) <= text.index(START):
        raise ValueError('invalid budget block')
    return text[text.index(START):text.index(END)+len(END)]


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--check', action='store_true')
    args = parser.parse_args()
    expected = block((ROOT/'project_public_budget_core.py').read_text(encoding='utf-8'))
    good = True
    for name in ('project_standing_plan.py', 'project_schedule_status.py'):
        path = ROOT/name
        current = path.read_text(encoding='utf-8')
        actual = block(current)
        if actual != expected:
            if args.check:
                print(f'{name}: budget block differs')
                good = False
            else:
                path.write_text(current.replace(actual, expected), encoding='utf-8')
    return 0 if good else 1


if __name__ == '__main__':
    raise SystemExit(main())
