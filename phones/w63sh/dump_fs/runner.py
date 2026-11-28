r"""W63SH dump_fs -- every EFS2 file over DIAG in one run.

Copies / first, then brew/ again, renaming each refused .mod .mif .sig .bar
in place to copy it. nvm/, .efs_private/ and dev.null are never copied.
"""
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import w63sh                                                        # noqa: E402

PROMPT = ("This dump doesn't use Picsel, and instead sets a persistent maintenance flag\n"
          "to access the filesystem. To dump the BREW appli this way, we temporarily\n"
          "rename all their files on the phone to avoid an extension blacklist, then rename\n"
          "them back. If the command dies partway through, rerun it before power cycling.\n"
          "Otherwise BREW files could end up stuck with the temp names, which can be unstable.\n"
          "Leave the phone on the standby screen, and press\n"
          "Enter to proceed.")

EXPECTED = {'nvm/': 'NV items, refused by the firmware',
            '.efs_private/': 'refused by the firmware',
            'dev.null': 'a device node'}


def run(desc, outdir, mod):
    s = w63sh.Session(mod, outdir, 'dump_fs')
    fs = os.path.join(outdir, 'phone_fs')
    copy, rc = None, 1
    try:
        if not s.open(PROMPT, need=('ext', 'mdm')):
            return s.rc
        if not s.set_flag():
            return 1
        diag = s.diag()
        if diag is None:
            return 1
        copy = w63sh.Copy(diag, s.log, fs)
        s.log('copying the file system')
        rc = copy.get(b'/')
        if rc == 0:
            s.log()
            s.log('copying the BREW applications by renaming each in place')
            rc = copy.get(b'brew', rename=True)
        return rc
    except KeyboardInterrupt:
        sys.stdout.write('\n')
        if s.log:
            s.log('interrupted')
        rc = 130
        return rc
    except Exception as e:
        # e.g. a pulled cable; the journal records any file left renamed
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
    left = w63sh.pending()
    if left:
        print('  !! %d file(s) on the phone are still under a temporary name:' % len(left))
        for old, tmp in left:
            print('       %s  (now %s)' % (w63sh.show(old), w63sh.show(tmp)))
        print('     !! RUN dump_fs AGAIN NOW. IT WILL FIX THE NAMES')
        print('     Until then BREW cannot find those applications, which is unstable.')
    elif os.path.exists(w63sh.JOURNAL):
        os.remove(w63sh.JOURNAL)
    print('  %s: %d files, %d bytes -> %s' % ('copied' if rc == 0 else 'STOPPED EARLY; copied so far',
                                            n, size, fs))
    bad = copy.not_copied() if copy else []
    for p, why in bad:
        if p in EXPECTED:
            print('    not copied (expected): %-16s %s' % (p, EXPECTED[p]))
    for p, why in bad:
        if p not in EXPECTED:
            print('    NOT COPIED: %s  (%s)' % (p, why))
    if rc != 0:
        print('  The run did not finish. check the logs. a rerun will')
        print('  start from scratch.')
    print('  The maintenance flag stays set on the phone.')
    print('=' * 68)
