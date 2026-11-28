r"""W63SH enable_diag -- set the maintenance flag and confirm the shell opens."""
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import w63sh                                                        # noqa: E402

PROMPT = ("This doesn't use Picsel, and instead sets a persistent maintenance flag that\n"
          "opens the phone's service shell and DIAG. Leave the phone on the standby\n"
          "screen, and press Enter to proceed.")


def run(desc, outdir, mod):
    s = w63sh.Session(mod, outdir, 'enable_diag')
    ok = False
    try:
        if not s.open(PROMPT, need=('ext',)):
            return s.rc
        ok = s.set_flag()
        return 0 if ok else 1
    except KeyboardInterrupt:
        sys.stdout.write('\n')
        if s.log:
            s.log('interrupted')
        return 130
    except Exception as e:
        if s.log:
            s.log('!! %s: %s', type(e).__name__, e)
        return 1
    finally:
        s.close()
        if s.log:
            print()
            print('=' * 68)
            print('  %s' % ('Maintenance flag successfully set.' if ok else
                            '!! The maintenance flag was NOT confirmed. See logs.'))
            print('=' * 68)
