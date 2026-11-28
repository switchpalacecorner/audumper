r"""W43S dump_fs -- every EFS2 file over DIAG in one run.

Opens DIAG itself when the phone has not been set up yet: the chain, the
stored setting, then a wait while the phone restarts on its own. After that
it runs cold.
"""
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import w43s                                                         # noqa: E402

PROMPT = ("This dump doesn't use Picsel. If DIAG isn't open on this phone yet, it will be\n"
          "opened first by writing a persistent maintenance flag. The phone will restart\n"
          "during this, that is expected. Leave the phone on the standby screen, and press\n"
          "Enter to proceed.")


def run(desc, outdir, mod):
    s = w43s.Session(mod, outdir, 'dump_fs')
    fs = os.path.join(outdir, 'phone_fs')
    copy, rc = None, 1
    try:
        if not s.open(PROMPT):
            return s.rc
        diag = s.diag(quiet=True)
        if diag is None:
            if not s.chain():
                return 1
            diag = s.diag()
            if diag is None:
                return 1
            if s.persist(diag) and s.wait_reboot():
                diag = s.diag()
                if diag is None:
                    return 1
        copy = w43s.Copy(diag, s.log, fs)
        s.log('copying the file system')
        rc = copy.get(b'/', rename=True)
        return rc
    except KeyboardInterrupt:
        sys.stdout.write('\n')
        if s.log:
            s.log('interrupted')
        rc = 130
        return rc
    except Exception as e:
        if s.log:
            s.log('!! %s: %s', type(e).__name__, e)
        rc = 1
        return rc
    finally:
        s.close()
        if s.log:
            report(fs, rc, copy)


def report(fs, rc, copy):
    n = size = 0
    for d, _, files in os.walk(fs):
        n += len(files)
        size += sum(os.path.getsize(os.path.join(d, f)) for f in files)
    print()
    print('=' * 68)
    left = w43s.pending()
    if left:
        print('  !! %d file(s) on the phone are still under a temporary name:' % len(left))
        for old, tmp in left:
            print('       %s  (now %s)' % (w43s.show(old), w43s.show(tmp)))
        print('     !! RUN dump_fs AGAIN NOW. IT WILL FIX THE NAMES')
        print('     Until then BREW cannot find those applications, which is unstable.')
    elif os.path.exists(w43s.JOURNAL):
        os.remove(w43s.JOURNAL)
    print('  %s: %d files, %d bytes -> %s'
          % ('copied' if rc == 0 else 'STOPPED EARLY; copied so far', n, size, fs))
    bad = copy.not_copied() if copy else []
    shown = set()
    for p, why in bad:
        if why in w43s.NEVER_ASK.values():
            if why not in shown:
                shown.add(why)
                print('    not read (expected): %s' % why)
            continue
        print('    NOT COPIED: %s  (%s)' % (p, why))
    if rc != 0:
        print('  Run interrupted, incomplete filesystem written')
    print('=' * 68)
